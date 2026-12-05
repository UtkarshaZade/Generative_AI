# Google Cloud Live Mode

Live Mode uses Application Default Credentials (ADC) for read-only Compute Engine
discovery and Cloud Monitoring CPU telemetry. It never requests or stores a
credential in the dashboard and does not create, resize, stop, or otherwise
modify cloud resources. Live recommendations are stored separately in
`data/live_app.db`; the research database is not used.

## Windows PowerShell setup

Run these commands from the repository root. Install the Google Cloud CLI
separately using Google's installation instructions; this project does not
install it or create cloud resources.

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements.txt
gcloud auth application-default login
$env:GOOGLE_CLOUD_PROJECT = "YOUR_PROJECT_ID"
gcloud services enable compute.googleapis.com monitoring.googleapis.com --project $env:GOOGLE_CLOUD_PROJECT
.\venv\Scripts\python.exe -m streamlit run dashboard\app.py
```

In the dashboard, select **Live Cloud Mode**, open **Cloud Accounts**, enter
the project ID, and connect. The ADC principal needs permission to list Compute
Engine instances and read machine type metadata (for example, Compute Viewer)
and to list Monitoring time series (for example, Monitoring Viewer). API
enablement and IAM changes may require a project administrator.

## Analysis limitations

Live CPU values come only from Cloud Monitoring. Missing telemetry remains
missing and is never treated as zero. Scheduling analysis requires at least
48 hours of valid telemetry and an explicitly selected `Delay-insensitive`
workload policy. Commitment and workload policies are supplied by the user;
they are not inferred from utilization.

Live estimates use the per-vCPU-hour and per-GB-hour rates entered in **Run
Analysis**. They are compute-only assumptions, not a Cloud Billing quote, and
exclude disks, network, taxes, and discounts. GCP machine-family candidate
prices are not configured, so Azure-priced rightsizing, Spot, and Reserved
recommendations are suppressed. Only the existing recurring-schedule detector
is used, with its scoring helper and hard-constraint validation. The Azure-rate
compounding engine is not used for live estimates.

Live approval records are informational in this phase. They do not invoke the
simulated research execution pipeline, and no GCP mutation or live execution
path is implemented.

## Telegram notifications

Copy `.env.example` to `.env` and set `TELEGRAM_BOT_TOKEN`. Keep `.env` private;
it is ignored by Git. Alternatively, set the token in the
process environment before launching Streamlit. The app loads `.env` values
only when the process environment has not already set them. In **Notifications**,
verify the bot token, send `/start` to the bot in Telegram, click **Discover
Chat ID**, select the intended private chat, and explicitly confirm before
saving its ID to `.env`. Use **Send Test Notification** only after selecting the
recipient. Failed Telegram deliveries can be retried from the notification
center; successful deliveries cannot be retried to avoid duplicates.
