//go:build aws

package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/sqs"
	"github.com/aws/aws-sdk-go-v2/service/ssm"
	"github.com/aws/aws-sdk-go-v2/service/ssm/types"
)

type fakeSSM struct {
	values map[string]string
	names  []string
}

type fakeAWSSQS struct {
	inputs []*sqs.SendMessageInput
}

func testAWSEventClient(t *testing.T, handler http.HandlerFunc) *dynamodb.Client {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	return newAWSEventClient(aws.Config{
		Region:           "eu-central-1",
		BaseEndpoint:     aws.String(server.URL),
		Credentials:      credentials.NewStaticCredentialsProvider("test-key", "test-secret", ""),
		HTTPClient:       server.Client(),
		RetryMode:        aws.RetryModeStandard,
		RetryMaxAttempts: 3,
	})
}

func TestAWSEventDeliverySurvivesDynamoDBWriteThrottling(t *testing.T) {
	const eventID = "87cb224b-ba88-4156-9233-55d4d878ac33"
	attempts := 0
	var savedPayload map[string]any
	client := testAWSEventClient(t, func(writer http.ResponseWriter, request *http.Request) {
		writer.Header().Set("Content-Type", "application/x-amz-json-1.0")
		switch request.Header.Get("X-Amz-Target") {
		case "DynamoDB_20120810.GetItem":
			_ = json.NewEncoder(writer).Encode(map[string]any{
				"Item": map[string]any{
					"event_id":    map[string]string{"S": eventID},
					"record_type": map[string]string{"S": "event"},
					"_revision":   map[string]string{"N": "7"},
					"payload": map[string]string{"S": `{"event_id":"` + eventID + `",` +
						`"registration_open_notified_recipients":["telegram:1"],"other_field":"preserved"}`},
				},
			})
		case "DynamoDB_20120810.UpdateItem":
			attempts++
			if attempts <= 3 {
				writer.WriteHeader(http.StatusBadRequest)
				_, _ = io.WriteString(writer, `{"__type":"ProvisionedThroughputExceededException","message":"write capacity exceeded"}`)
				return
			}
			var input struct {
				Values map[string]map[string]string `json:"ExpressionAttributeValues"`
			}
			if err := json.NewDecoder(request.Body).Decode(&input); err != nil {
				t.Error(err)
			}
			if input.Values[":expected_revision"]["N"] != "7" || input.Values[":next_revision"]["N"] != "8" {
				t.Errorf("revision protection lost: %#v", input.Values)
			}
			if err := json.Unmarshal([]byte(input.Values[":payload"]["S"]), &savedPayload); err != nil {
				t.Error(err)
			}
			_, _ = io.WriteString(writer, `{}`)
		default:
			t.Errorf("unexpected DynamoDB operation: %s", request.Header.Get("X-Amz-Target"))
			writer.WriteHeader(http.StatusBadRequest)
		}
	})
	repository := awsEventRepository{client: client, table: "events"}
	if attempts := client.Options().Retryer.MaxAttempts(); attempts != 20 {
		t.Fatalf("DynamoDB retry budget must remain bounded at 20 attempts, got %d", attempts)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	now := time.Date(2026, 11, 29, 15, 0, 0, 0, time.UTC)
	if err := repository.markRegistrationDelivered(ctx, eventID, []string{"telegram:1", "vk:2"}, now); err != nil {
		t.Fatalf("delivery progress lost after transient throttling: %v", err)
	}
	if attempts != 4 || savedPayload["other_field"] != "preserved" || savedPayload["updated_at"] != now.Format(time.RFC3339Nano) {
		t.Fatalf("unexpected persisted delivery: attempts=%d payload=%#v", attempts, savedPayload)
	}
	recipients := savedPayload["registration_open_notified_recipients"].([]any)
	if len(recipients) != 2 || recipients[0] != "telegram:1" || recipients[1] != "vk:2" {
		t.Fatalf("delivery markers lost or duplicated: %#v", recipients)
	}
}

func TestAWSEventClientStopsRetryingWhenInvocationIsCancelled(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	attempts := 0
	client := testAWSEventClient(t, func(writer http.ResponseWriter, request *http.Request) {
		attempts++
		writer.Header().Set("Content-Type", "application/x-amz-json-1.0")
		writer.WriteHeader(http.StatusBadRequest)
		_, _ = io.WriteString(writer, `{"__type":"ProvisionedThroughputExceededException","message":"write capacity exceeded"}`)
		cancel()
	})
	_, err := client.Scan(ctx, &dynamodb.ScanInput{TableName: aws.String("events")})
	if !errors.Is(err, context.Canceled) || attempts != 1 {
		t.Fatalf("cancelled invocation kept retrying: attempts=%d error=%v", attempts, err)
	}
}

func TestAWSEventClientDoesNotRetryPermanentDynamoDBErrors(t *testing.T) {
	attempts := 0
	client := testAWSEventClient(t, func(writer http.ResponseWriter, request *http.Request) {
		attempts++
		writer.Header().Set("Content-Type", "application/x-amz-json-1.0")
		writer.WriteHeader(http.StatusBadRequest)
		_, _ = io.WriteString(writer, `{"__type":"ValidationException","message":"invalid request"}`)
	})
	_, err := client.Scan(context.Background(), &dynamodb.ScanInput{TableName: aws.String("events")})
	if err == nil || attempts != 1 {
		t.Fatalf("permanent failure retried or discarded: attempts=%d error=%v", attempts, err)
	}
}

func TestAWSNotificationsCompleteForPermanentlyUnreachableVKRecipient(t *testing.T) {
	for _, code := range []int{901, 902, 5, 6, 10, 100} {
		t.Run(fmt.Sprint(code), func(t *testing.T) {
			requests := 0
			server := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
				requests++
				writer.Header().Set("Content-Type", "application/json")
				_, _ = fmt.Fprintf(writer, `{"error":{"error_code":%d,"error_msg":"refused"}}`, code)
			}))
			defer server.Close()
			now := time.Date(2026, 11, 1, 0, 0, 0, 0, time.UTC)
			events := &fakeEventRepository{events: []plannedEvent{{EventID: "game", RegistrationOpenAt: timePointer(now)}}}
			service := scheduler{
				events:     events,
				recipients: fakeRecipients{identities: []identity{{Platform: "vk", UserID: 407619043}}},
				notifier: &directNotifier{
					client:                      server.Client(),
					vkURL:                       server.URL,
					skipUnreachableVKRecipients: true,
				},
				publisher: &fakePublisher{},
			}
			for range 2 {
				if _, err := service.run(context.Background(), now); err != nil {
					t.Fatal(err)
				}
			}
			if code == 901 || code == 902 {
				if requests != 1 || len(events.completed) != 1 {
					t.Fatalf("permanent refusal retried: requests=%d completed=%v", requests, events.completed)
				}
			} else if requests != 2 || len(events.completed) != 0 {
				t.Fatalf("retryable rejection discarded: requests=%d completed=%v", requests, events.completed)
			}
		})
	}
}

func TestLegacyNotifierKeepsVKRefusalBehavior(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		_, _ = io.WriteString(writer, `{"error":{"error_code":901,"error_msg":"refused"}}`)
	}))
	defer server.Close()
	notifier := directNotifier{client: server.Client(), vkURL: server.URL}
	if err := notifier.sendVK(context.Background(), 42, "request", "text", nil); err == nil {
		t.Fatal("legacy refusal behavior changed")
	}
}

func (client *fakeAWSSQS) SendMessage(
	_ context.Context,
	input *sqs.SendMessageInput,
	_ ...func(*sqs.Options),
) (*sqs.SendMessageOutput, error) {
	client.inputs = append(client.inputs, input)
	return &sqs.SendMessageOutput{}, nil
}

func TestAWSCommandPublisherUsesOneOrderedGroup(t *testing.T) {
	client := &fakeAWSSQS{}
	publisher := &awsCommandPublisher{client: client, fifoURL: "queue-url"}
	command := orderedCommand{
		SchemaVersion: 1,
		OperationID:   "11111111-1111-4111-8111-111111111111",
		EventID:       "event-a1",
		Operation:     "SCHEDULED_CLOSE_EVENT",
		Platform:      "system",
		Payload:       map[string]any{},
		ReplyContext:  emptyReplyContext(),
		CreatedAt:     time.Date(2026, 10, 11, 0, 0, 0, 0, time.UTC),
	}

	if err := publisher.publish(context.Background(), command); err != nil {
		t.Fatal(err)
	}
	if len(client.inputs) != 1 || aws.ToString(client.inputs[0].MessageGroupId) != awsOrderedMessageGroup {
		t.Fatalf("unexpected SQS inputs: %#v", client.inputs)
	}
}

func (client *fakeSSM) GetParameter(
	_ context.Context,
	input *ssm.GetParameterInput,
	_ ...func(*ssm.Options),
) (*ssm.GetParameterOutput, error) {
	name := aws.ToString(input.Name)
	client.names = append(client.names, name)
	value := client.values[name]
	return &ssm.GetParameterOutput{Parameter: &types.Parameter{Value: aws.String(value)}}, nil
}

func TestAWSRuntimeGateRequiresBothControls(t *testing.T) {
	t.Setenv("APPLICATION_MODE", "standby")
	t.Setenv("MUTATIONS_ENABLED", "false")
	if awsRuntimeEnabled() {
		t.Fatal("standby runtime accepted work")
	}
	t.Setenv("APPLICATION_MODE", "active")
	if awsRuntimeEnabled() {
		t.Fatal("active mode accepted work without mutation control")
	}
	t.Setenv("MUTATIONS_ENABLED", "true")
	if !awsRuntimeEnabled() {
		t.Fatal("active runtime rejected work")
	}
}

func TestAWSRuntimeConfigurationReadsOnlyNotifierSecrets(t *testing.T) {
	for _, key := range []string{"TG_ADMIN_IDS", "VK_ADMIN_IDS", "TG_GAMEMASTER_IDS", "VK_GAMEMASTER_IDS"} {
		t.Setenv(key, "[]")
	}
	client := &fakeSSM{values: map[string]string{
		"/larp-bot/production/cloudflare-egress-hmac-secret": "egress-secret",
		"/larp-bot/production/vk-access-token":               "vk-token",
	}}
	config, err := loadAWSRuntimeConfiguration(context.Background(), client, awsNotifierEnvironment{
		ParameterPrefix: "/larp-bot/production/",
	})
	if err != nil {
		t.Fatal(err)
	}
	if config.Values["AWS_TO_CF_EGRESS_HMAC_SECRET"] != "egress-secret" ||
		config.Values["VK_ACCESS_TOKEN"] != "vk-token" {
		t.Fatalf("unexpected runtime config: %#v", config.Values)
	}
	if len(client.names) != 2 {
		t.Fatalf("unexpected SSM reads: %#v", client.names)
	}
}

func TestAWSRuntimeConfigurationIsCachedForWarmInvocations(t *testing.T) {
	for _, key := range []string{"TG_ADMIN_IDS", "VK_ADMIN_IDS", "TG_GAMEMASTER_IDS", "VK_GAMEMASTER_IDS"} {
		t.Setenv(key, "[]")
	}
	awsRuntimeConfigCacheMu.Lock()
	awsRuntimeConfigCache = nil
	awsRuntimeConfigCacheMu.Unlock()
	t.Cleanup(func() {
		awsRuntimeConfigCacheMu.Lock()
		awsRuntimeConfigCache = nil
		awsRuntimeConfigCacheMu.Unlock()
	})
	first := &fakeSSM{values: map[string]string{
		"/larp-bot/production/cloudflare-egress-hmac-secret": "egress-secret",
		"/larp-bot/production/vk-access-token":               "vk-token",
	}}
	second := &fakeSSM{values: map[string]string{}}
	env := awsNotifierEnvironment{ParameterPrefix: "/larp-bot/production/"}

	if _, err := cachedAWSRuntimeConfiguration(context.Background(), first, env); err != nil {
		t.Fatal(err)
	}
	if _, err := cachedAWSRuntimeConfiguration(context.Background(), second, env); err != nil {
		t.Fatal(err)
	}
	if len(first.names) != 2 || len(second.names) != 0 {
		t.Fatalf("unexpected SSM reads: first=%#v second=%#v", first.names, second.names)
	}
}

func TestDynamoEventPayloadMapsLosslesslyToLifecycleEvent(t *testing.T) {
	payload, err := json.Marshal(map[string]any{
		"event_id":                              "event-a1",
		"name":                                  "Game",
		"game_date":                             "2026-10-20",
		"status":                                "CREATED",
		"registration_open_at":                  "2026-10-10T03:00:00Z",
		"registration_open_notified_recipients": []string{"telegram:1"},
		"registration_open_notification_completed_at": nil,
		"confirmation_open_at":                        "2026-10-11T03:00:00+00:00",
		"confirmation_deadline":                       "2026-10-12T03:00:00.123456+00:00",
		"scheduled_close_at":                          "2026-10-19T03:00:00Z",
		"scheduled_close_operation_id":                "operation-1",
		"scheduled_close_completed_at":                nil,
		"archived_at":                                 nil,
	})
	if err != nil {
		t.Fatal(err)
	}
	event, err := plannedEventFromPayload(string(payload))
	if err != nil {
		t.Fatal(err)
	}
	if event.EventID != "event-a1" || event.Name != "Game" || event.GameDate.Format("2006-01-02") != "2026-10-20" {
		t.Fatalf("unexpected event: %#v", event)
	}
	if event.ConfirmationDeadline == nil || event.ConfirmationDeadline.Nanosecond() != 123456000 {
		t.Fatalf("timestamp precision was not preserved: %#v", event.ConfirmationDeadline)
	}
	if !event.RegistrationOpenAt.Equal(time.Date(2026, 10, 10, 3, 0, 0, 0, time.UTC)) {
		t.Fatalf("unexpected registration time: %#v", event.RegistrationOpenAt)
	}
}
