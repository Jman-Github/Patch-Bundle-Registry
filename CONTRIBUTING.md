# Contributing

Help improve the catalog by suggesting a source, reporting a problem, or submitting a pull request.

## Suggest a patch source

Open an [issue](https://github.com/Jman-Github/Patch-Bundle-Registry/issues) with the repository URL, bundle format, and available release channels.

To submit a source directly, edit [config/sources.json](config/sources.json) and follow an existing entry for the same format and hosting provider.

- Add one entry per repository, using a unique, descriptive key.
- Use the normal repository URL in `patches`, such as `https://github.com/owner/repo` or `https://gitlab.com/group/project`. The refresh converts it to the provider's API URL automatically.
- Stable, prerelease, latest, and historical releases are discovered automatically; separate channel entries are unnecessary.
- For a self-hosted server, first map its hostname to `github`, `gitlab`, or `gitea` in `config/git-hosts.json`.
- Set `integrations: false` when no separate integrations APK is needed. For legacy bundles requiring one, set `integrations: true` and add `integration` with its normal repository URL immediately after it. Keep this enabled if historical releases still need integrations.
- Include `disabled: false` for an active source. Setting it to `true` disables every channel and format from that repository; an optional `unavailable_reason` explains why.

Include an example release artifact and update the source inventory. Pushes to `main` and `bundles` run **Validate patch catalog**. To refresh the catalog after a source change, run **Refresh patch catalog** from the Actions tab or dispatch that workflow externally.

## Report a problem

Include the source, selected version, and steps to reproduce the issue. For compatibility problems, include your manager and app version.

## Code contributions

Follow the surrounding code style and include relevant validation with your pull request. Python tests run with `python -m pytest`; API tests run with `npm test`.

Keep the existing site layout and retain upstream attribution and license notices when changing adapted frontend files.

For questions, use [Discussions](https://github.com/Jman-Github/Patch-Bundle-Registry/discussions).

## Correct application metadata

Application names and icon URLs are cached from F-Droid's indexes and Google Play during refreshes. Packages with no public listing keep their package name.

To correct a name or provide metadata for an unlisted application, add an entry to `config/apps.json` keyed by its Android package name, with `app_name` and an optional HTTPS `icon_url`. These entries override provider metadata:

```json
{
  "com.example.app": {
    "app_name": "Example",
    "icon_url": "https://example.com/app-icon.png"
  }
}
```

## Preview website changes

From the repository root, run `python scripts/preview_site.py --live` and open <http://localhost:8790>. The preview serves your working-tree website files and reads data from the live catalog. Press Ctrl+C to stop the server.

To test against a local catalog snapshot, run `python scripts/preview_site.py`. With a snapshot in `database/`, this builds a separate catalog in `internal/site-preview` using your current configuration. It uses live data if a local snapshot is unavailable. Add `--refresh-apps` in local snapshot mode to fetch fresh F-Droid and Google Play names and icons.

## Validate bundle JSON

Run `python scripts/validate_json.py` to check both schemas and their example payloads, even on a fresh checkout. The script also checks cached files ending in `-patches-bundle.json` or `-patches-list.json` and reports other JSON files separately. Pass individual file paths to limit the artifact checks.

## Validate API changes

Preserve existing REST and GraphQL fields, numeric IDs, manager import URLs, and upstream attribution. Changes to historical queries should include pagination coverage beyond 100 records and preserve original changelogs and asset metadata.

Run `npm test` for API and compatibility tests. For Worker changes, also run `npm run build:worker`, `npm run test:runtime` and `npm run test:runtime:d1`. The runtime checks run locally without cloud credentials. Include the relevant results with your pull request.

## Deploy the Worker

Use the [Deploy patch catalog API workflow](.github/workflows/catalog-worker.yml) for reviewed changes on `bundles`. `npm run deploy:worker` exits without deploying because the checked-in Wrangler file lacks the generated backend bindings. Verify staging first with its separate Access configuration. Production D1 requires `ACTIVATE` and a ready catalog. Both targets check that `/health` returns `ok: true` and a 24-character lowercase hexadecimal generation.
