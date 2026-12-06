# GCP Showcase Deployment & Cost Control

Deploy the `00 - CloudFunctions-AsyncUserRegisterApi` showcase backend to Google Cloud in **`us-central1`** (Always-Free Tier eligible) with strict scale-to-zero limits.

## Cost & Anti-Abuse Guardrails

| Setting | Value | Protection / Monthly Showcase Cost (`us-central1`) |
| --- | --- | --- |
| `--min-instances` | `0` | **\$0.00/mo** when idle |
| `--max-instances` | `1` | Hard ceiling against scale-out bills |
| `--timeout` / `--concurrency` | `15s` / `20` | Blocks slowloris/hung requests |
| Rate Limit & Body Cap | `10 req/min/IP`, `4 KB` | Rightmost-XFF IP + `60/min` global ceiling |
| Daily Circuit Breaker | `200 writes`, `1k reads/day` | Halts Firestore & Pub/Sub writes before free tier fills |
| Runtime Service Account | `sa-register-showcase` | Scoped only to Firestore user + `user-registered` publish |
| `--memory` | `256Mi` | Covered by 2M free invocations + 360k GB-sec/mo |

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
