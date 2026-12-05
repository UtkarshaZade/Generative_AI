# AI Cloud Waste Negotiator V2 Demo Guide

## Start the application

Run from the repository root in Windows PowerShell:

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -m streamlit run dashboard\app.py
```

The existing command-line analysis entry point remains available:

```powershell
.\venv\Scripts\python.exe dashboard\app.py --cli
```

## Connect Google Cloud (read-only)

Install the Google Cloud CLI separately if it is not already installed. This
project does not install it or create cloud resources.

```powershell
gcloud auth application-default login
$env:GOOGLE_CLOUD_PROJECT = "cloud-waste-negotiator"
gcloud services enable compute.googleapis.com monitoring.googleapis.com --project $env:GOOGLE_CLOUD_PROJECT
```

In the dashboard, switch to **Live Cloud Mode** → **Cloud Accounts**, enter
`cloud-waste-negotiator`, and click **Connect**. The account needs permission to
list Compute Engine instances and machine types and to read Cloud Monitoring
time series. This integration is read-only: it does not create, resize, stop,
or otherwise change resources.

Select the discovered instance to view its name, ID, zone, machine type, status,
vCPU, RAM, creation time, and labels. Choose a telemetry window and click
**Load CPU telemetry**. Only returned Monitoring readings are plotted; missing
data is never converted to zero. Scheduling analysis requires at least 48 hours
of valid telemetry and an explicit eligible workload policy.

**Current verified project observation:** the project contained one running
`e2-micro` instance (`cloud-waste-demo-vm`) in `us-central1-a` with 2 vCPUs and
1 GiB RAM. The available seven-day query returned only about 1.25 hours of
observations, so it does not meet the 48-hour scheduling requirement. The
dashboard should explain this limitation and must not invent an opportunity.
Re-run discovery and telemetry checks during the presentation because cloud
state can change.

## Configure Telegram notifications

Create a local `.env` file and edit it without sharing its contents:

```powershell
Copy-Item .env.example .env
notepad .env
```

Set `TELEGRAM_BOT_TOKEN` locally. Keep `.env` private; it is ignored by Git and
the application never displays the token. In **Notifications**:

1. Click **Verify bot token (getMe)**.
2. Open the bot in Telegram and send `/start` or another message.
3. Click **Discover Chat ID**.
4. Select the intended private chat and check the recipient confirmation box.
5. Click **Save selected Chat ID to .env**.
6. Click **Send Test Notification** explicitly to verify delivery.

No message is sent to a discovered recipient before the user selects and
confirms it. If discovery returns no chats, send the bot a message and retry.
If Telegram reports a webhook conflict for `getUpdates`, use a bot without a
webhook configured. Failed deliveries can be retried from the notification
center; a recorded successful delivery is not sent again.

## 5–7 minute presentation workflow

1. **Overview (30–45 sec):** show the current operating mode, resource and
   recommendation counts, estimated monthly savings, and the distinction
   between cumulative records and latest-per-VM metrics.
2. **Live Cloud Mode → Cloud Accounts and VM Inspector (60–90 sec):** connect
   to the project, show actual instance metadata, then load CPU telemetry.
   Point out the observed telemetry span and the explicit 48-hour eligibility
   requirement. The currently verified VM has insufficient telemetry; do not
   present a fabricated live recommendation.
3. **Research Mode → Run Analysis (90–120 sec):** run a small seeded sample
   (100 VMs is the minimum dashboard setting) with telemetry enabled. Show
   progress and the Accepted / Do nothing / Escalated counts.
4. **Proposal and arbitration detail (45–60 sec):** select a VM to show its
   individual agent proposals, the negotiation/arbitration result, risk and
   explanation.
5. **Notifications (30–45 sec):** show the consolidated analysis-run
   notification and mode labels. If Telegram is configured, send the test
   notification only after recipient confirmation.
6. **Approval Queue (60–90 sec):** select an accepted recommendation requiring
   authorization, add an optional approval comment, and approve it. Select a
   different recommendation and reject it with a reason. Show the audit entry
   and corresponding notification events. Escalations remain unresolved even
   if authorization is recorded; rejection prevents execution.
7. **Execution & Monitoring, then Research Evaluation (45–60 sec):** show
   simulated execution/monitoring for eligible research recommendations and,
   if appropriate, perform a simulated rollback. Finish with the saved B1/B2/
   Full comparison. Live approvals are authorization-only and never enter this
   simulated execution path.

The research workflow can produce no pending recommendations for a small
sample. If so, run another seeded sample and review the current queue. Do not
approve a recommendation solely to force a particular demonstration outcome.

## Actual cloud integration vs. simulation

- **Actual GCP reads:** instance discovery, machine metadata, and Cloud
  Monitoring CPU readings use ADC and Google APIs.
- **Research mode:** uses the local dataset, existing optimization agents,
  arbitration, research SQLite store, and simulated execution/monitoring/
  rollback.
- **Live recommendations:** use the separate live SQLite store and configured
  GCP pricing assumptions. Approvals record authorization only. No live cloud
  execution or mutation exists.
- **Savings:** are estimates. GCP estimates use configured compute-only rates;
  they are not Cloud Billing quotes and exclude disks, network, taxes, and
  discounts.

## Troubleshooting

- **Cannot connect:** check the project ID, run `gcloud auth application-default
  login`, verify Compute Engine and Cloud Monitoring APIs are enabled, and ask
  an administrator to confirm read permissions.
- **No telemetry / short span:** check that Monitoring is enabled and allow
  time for metrics to accumulate. The 48-hour scheduling requirement cannot be
  bypassed by selecting a larger query window.
- **No Telegram chats:** send `/start` to the bot and click **Discover Chat ID**
  again. Do not save an unintended recipient.
- **Telegram delivery failed:** verify the local bot configuration and network,
  then use **Retry Telegram delivery**. A successful delivery is protected
  against duplicate retry.
- **No research approvals:** vary the seed or sample size and run analysis
  again; recommendations requiring authorization depend on the data and
  existing policy.

## Manual test VM cleanup

This application does not create test VMs. If you separately created a
demonstration VM, identify it in the Google Cloud Console and verify its
project, name, and zone before removal. Deletion is irreversible. Only after
confirming that it is your disposable test VM, delete it from the Console or
run this command with the exact values:

```powershell
gcloud compute instances delete TEST_VM_NAME --zone TEST_VM_ZONE --project TEST_PROJECT_ID
```

Do not run the command against a production or shared instance.
