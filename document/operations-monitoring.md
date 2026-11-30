# Operations monitoring

The CloudWatch dashboard and alarms are managed by
`cloudformation/monitoring-stack.yaml` and deployed automatically after the
patient stack by `.github/workflows/deploy.yaml`. The doctor portal EC2
instance is also managed by this stack. The dashboard is named
`medislot-operations`; the stack also exports the SNS alarm topic ARN and
provides the `DoctorPortalUrl` output.

For environments that already have `DoctorPortalInstance` in the doctor stack,
push the changes and let the regular deployment apply the IAM permissions; it
will stop safely before updating the doctor stack. Then run the **Migrate
Doctor Portal To Monitoring Stack** workflow. First select `plan` and review
the CloudFormation refactor actions. Continue only if the preview moves the
existing instance without replacing or deleting it. Then select `execute` and
provide the reviewed refactor ID. Rerun the regular deployment after the
migration. The normal deployment workflow blocks doctor-stack updates while
the instance remains in the doctor stack, preventing accidental termination.
New environments create the instance directly in the monitoring stack.
Deleting the monitoring stack also deletes the portal EC2 instance, including
its public IP and instance-local session files/Flask secret. Redeploying the
stack creates a new instance and URL.

Lambda functions in the auth, doctor, and patient stacks use CloudWatch JSON
log format. Application metrics are published in the `medislot` namespace.
Metrics appear after the corresponding application activity has occurred.

The dashboard includes API Gateway request/error counts and p50/p99 latency;
Lambda invocation, error, duration, and throttle data; DynamoDB capacity,
throttles, and conditional failures; notification queue depth and age;
reschedule execution and compensation metrics; RDS health; authentication
outcomes; and MediSlot business metrics.

Business metrics include `AppointmentsBooked`, `BookingConflictRetries`,
`ReschedulesSucceeded`, `BookingsRejectedFull`, `ReschedulesCompensated`,
`CancellationsByTier`, `RefundAmountTotal`, `WaitlistPromotions`,
`NotificationsDispatched`, `OffersExpired`, `SlotUtilisationPercent`, and
`NoShowRate`. `NotificationsDispatched` counts SNS accepting the publish; it
does not confirm delivery to a topic subscriber.

Alarms send notifications to the stack-managed SNS topic:

- API Gateway 5xx rate above 5% in a five-minute period.
- Any tracked Lambda function's error rate above 5% in a five-minute period.
- Booking conditional-check failure rate above 5%.
- Any notification reaching its final failure state after five attempts.
- Any reschedule compensation path.
- RDS CPU utilization above 70%.

The conditional-check rate alarm uses booking reservation attempt metrics.
Native DynamoDB conditional-check failures across the environment are also
shown on the dashboard.

To receive alarm emails, set `AlarmEmail` in
`parameters/monitoring-parameters.json` before deploying. AWS SNS sends a
subscription confirmation message to that address; confirm it before expecting
email notifications. Leaving it empty still creates the SNS topic and connects
all alarms to it, but does not subscribe an endpoint.

Patient appointment emails are separately opt-in from the patient dashboard's
Profile page. A patient must confirm SNS's subscription email; the SNS
subscription filters messages to that patient's `patient_id`. Do not manually
subscribe an unfiltered address to the shared appointment topic because that
would expose events for all patients to that address.
