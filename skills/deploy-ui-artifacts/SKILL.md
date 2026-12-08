---
name: deploy-ui-artifacts
description: Use when asked to publish a static UI artifact to Azure Blob Storage and return an HTTPS link, including an HTML report, interactive prototype, or static frontend build.
---

# Deploy UI artifacts

Publish only on request and only when the entire bundle is approved for anonymous
read access. Anyone who can reach the static website can read every uploaded
file without signing in, even if the storage account disables anonymous blob
access. Use `share-artifacts` for private Tailscale handoffs and local previews.
Azure Blob static hosting serves built files. Projects that require a server
runtime need a host that provides it.

## Resolve the destination

Use the storage account named in the request first. Otherwise, read
`~/.config/agent-skills/ui-artifacts-account` as data. This optional nonsecret file
contains one Azure Storage account name on a single line. If the selected name is
missing or invalid, ask for the intended destination. Use the signed-in Azure CLI
identity with account and Blob service read access and permission to list and
write blobs in `$web`. Pass `--auth-mode login` for blob commands. If access fails,
report the error and keep the artifact local. Leave account settings and
permissions as configured.

Set `account` to the selected name. Use the intended subscription, adding
`--subscription` to the Azure commands if needed.

```bash
az storage account show --name "$account" \
  --query 'primaryEndpoints.{blob:blob,website:web}' --output json
```

Set `blob_endpoint` and `website_endpoint` from `blob` and `website`. Confirm the
website endpoint is HTTPS and the static website is already enabled.

```bash
az storage blob service-properties show --account-name "$account" \
  --blob-endpoint "$blob_endpoint" --auth-mode login \
  --query staticWebsite --output json
```

## Prepare and publish

1. Choose a fresh `prefix`, a lowercase slug with a unique suffix. Set
   `artifact_dir` to a dedicated directory containing only the entry HTML and
   its intended assets. Inspect the full file list, including hidden files.
   Remove symlinks, project sources, secrets, and confidential material from the
   bundle before upload.
2. Preserve nested asset paths. For a build, use relative asset URLs or set its
   base path to `/<prefix>/` before building. Check root-relative URLs and routes.
   Use hash routes or emit actual entry files for deep links. A client-side
   history route with no matching file can return 404 on reload.
3. Confirm the prefix is empty. The list command must succeed and return `[]`.

   ```bash
   az storage blob list --account-name "$account" --blob-endpoint "$blob_endpoint" \
     --auth-mode login --container-name '$web' --prefix "$prefix/" --num-results 1 \
     --query '[].name' --output json
   ```

4. Review the dry run for the intended file paths and per-file content types.
   Let Azure CLI infer MIME types by extension. After confirming the plan, rerun
   the command without `--dryrun` to publish. Keep `--overwrite false`.

   ```bash
   az storage blob upload-batch --account-name "$account" \
     --blob-endpoint "$blob_endpoint" --auth-mode login --source "$artifact_dir" \
     --destination '$web' --destination-path "$prefix" --overwrite false \
     --output json --dryrun
   ```

## Verify and hand over

Check that every planned file uploaded by comparing the returned paths with the
dry run. If the batch fails or returns incomplete results, rerun the prefix
listing with `--num-results '*'` and compare the remote blob names with the dry
run. If the listing fails too, report that the uploaded file set is unknown.

Build the URL from the HTTPS website endpoint, prefix, and explicit entry
filename, preserving case and URL-encoding path segments when needed. For
`index.html` the URL is `${website_endpoint%/}/$prefix/index.html`.

Fetch the entry URL without credentials and confirm a successful response and the
intended page content. Fetch required assets and check representative response
types for HTML, JavaScript, and CSS present in the artifact. Open the deployed
page in a browser and exercise the main interaction when behavior matters.
Azure network restrictions can still apply. Verify from the intended audience's
network when practical. Otherwise, state where access was verified.

Return the verified HTTPS link and state that viewing is anonymous. If the batch
is partial or public verification fails, report exactly what failed and which
checks ran. Files already uploaded may be visible. After resolving the cause, use
a fresh prefix for a retry.

[Azure Storage static websites](https://learn.microsoft.com/en-us/azure/storage/blobs/storage-blob-static-website)
and the [Azure CLI upload-batch reference](https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-upload-batch).
