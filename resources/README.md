# Official resources

`scripts/upload_resources.py` seeds official engines, skins, particles, effects and backgrounds.
Later runs update their files, versions and operational engine settings. Edit the stored names, tags, texts and engine defaults
in the staff dashboard. The upload script resolves previous names so the original folder still
updates a renamed item. Remove a seeded resource's folder when retiring it so a later upload
doesn't recreate it.

Credits: NextRUSH+ and its skins, particles and effects build on Proseka Rush,
https://github.com/hyeon2006/sonolus-pjsekai-js

## Layout

`<kind>/<name>/`, where the folder name is the initial Sonolus item name. Every folder has
`thumbnail.png` and `resource.json`, plus the files below.

| kind | files |
| --- | --- |
| `engine` | `EnginePlayData`, `EngineWatchData`, `EnginePreviewData`, `EngineTutorialData`, `EngineConfiguration` (gzip JSON), `EngineRom` (optional) |
| `skin` | `data` (gzip JSON), `texture` (PNG) |
| `particle` | `data` (gzip JSON), `texture` (PNG) |
| `effect` | `data` (gzip JSON), `audio` (zip) |
| `background` | `data`, `configuration.json.gz` (gzip JSON), `image.png` |

## resource.json

```json
{
    "title": "v3 Skin 01 EN",
    "subtitle": "Next RUSH+",
    "author": "Hyeon2#7895",
    "description": "",
    "settings": {}
}
```

`author` is free text, `null` for none. The Sonolus version isn't here: `constants.yml` `resources.versions`
holds the ones Sonolus expects. `settings` depends on the kind:

- `engine`: `skin`, `skin_locales` (locale code to skin name), `effect`, `particle` (names of official
  resources here), `background` (a background on the Sonolus server), `sort_order`, `can_be_ranked`,
  `unrankable_options`, `standard_rankable_options`, `config_overrides` (option name to the fields replaced).
- `skin`: `engines` (engine names it's for, empty for any), `themes` (default skin options), and `locale`.
- `particle`: `engine_specific` (hide it from the default particle options).
- `effect` and `background`: no settings.

## Deploying the catalog

Before migration 0009, pause writes, back up the schema-8 database and its referenced storage
objects, and stop all schema-8 backend and maintenance processes before applying the migration.
Disable every scheduled job from that release, including `clean_orphans`, `upload_resources`,
and `promote_resource`. The old cleaner can mistake UUID-based prefixes and the original
prefixes of renamed resources for orphans and delete live files. The old uploader can reseed
former names and overwrite dashboard-managed defaults. Use the schema-9 tools after the upgrade
and roll out this backend before the dashboard.

Schedule applied orphan sweeps to remove unreferenced objects, including files superseded by a
combined rename and replacement. Allow read-only scans at any time. Before running
`clean_orphans --apply`, pause resource-file writes from the API and administrative jobs such as
`upload_resources` and `promote_resource`. Wait for in-flight writes to finish and keep the
writers paused until cleanup finishes. An upload can reuse an old object key after the cleaner's
last database check.

The previous backend requires schema 8. Restoring the pre-migration backup loses writes committed
after the backup, and objects referenced by that backup may have been replaced or removed.
Before restoring, roll back the dashboard to a version compatible with the target backend or
take the dashboard out of service. Stop writes and cleanup, preserve a separate copy of the
current database and affected storage objects, and identify post-backup changes to replay or
reconcile. Restore the schema-8 database, then restore any missing or changed objects from the
pre-migration storage backup to their original keys. Keep writers and cleanup paused until
every restored resource points to the expected files.

Deploy the updated Sonolus server before selecting a dashboard-managed background. Before rolling
Sonolus back, restore engine background settings supported by the old server and let its
resource-cache snapshots refresh.
