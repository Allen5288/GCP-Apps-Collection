# GCP Showcase Deployment & Cost Control

Deploy the `00 - CloudFunctions-AsyncUserRegisterApi` showcase backend to Google Cloud in **`us-central1`** (Always-Free Tier eligible) with strict scale-to-zero limits.

## Cost Guardrails

| Setting | Value | Monthly Showcase Cost (`us-central1`) |
| --- | --- | --- |
| `--min-instances` | `0` | **\$0.00/mo** when idle |
| `--max-instances` | `2` | Hard cap against traffic spikes |
| `--memory` | `256Mi` | Covered by 2M free invocations + 360k GB-sec/mo |
| Firestore Native | `(default)` | Free up to 1 GiB storage & 50k reads/day |
| Cloud Pub/Sub | `user-registered` | Free up to 10 GiB/month |

## Deploy

```bash
export GCP_PROJECT_ID="your-gemini-project-id"
chmod +x showcase-deploy/deploy-showcase.sh showcase-deploy/teardown-showcase.sh
./showcase-deploy/deploy-showcase.sh
```

The script prints the deployed HTTPS URL (`https://...run.app`). Open:

`https://allen5288.github.io/GCP-Apps-Collection/?api=<DEPLOYED_URL>`

or paste that URL into `SHOWCASE_CONFIG.apiBaseUrl` inside `docs/index.html`.

## Teardown

```bash
GCP_PROJECT_ID="your-gemini-project-id" ./showcase-deploy/teardown-showcase.sh
```
