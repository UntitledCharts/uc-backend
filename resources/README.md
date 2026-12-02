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
objects, and stop and disable every `clean_orphans` job that uses the old release. The old cleaner
can delete live official files by mistaking UUID-based prefixes or the original prefixes of
renamed resources for orphans.
After upgrading, resume cleanup only with the matching schema-9 cleaner. Run it without
`--apply` first to inspect the proposed deletions. Roll out this backend before the dashboard.

The previous backend requires schema 8. Restoring the pre-migration backup loses writes committed
after the backup, and objects referenced by that backup may have been replaced or removed.
Before restoring, stop writes and cleanup, preserve a separate copy of the current database and
affected storage objects, and identify post-backup changes to replay or reconcile. Verify that the
restored records and their files agree before resuming traffic or cleanup.

Deploy the updated Sonolus server before selecting a dashboard-managed background. Before rolling
Sonolus back, restore engine background settings supported by the old server and let its
resource-cache snapshots refresh.
