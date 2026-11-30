# Official resources

The engines, skins, particles and effects UntitledCharts ships. `scripts/upload_resources.py` uploads
them to storage under `resources/official/<kind>/<name>/<sha1>` and makes them official resources; each
run replaces the files and metadata of the ones already uploaded, so this folder is the source of truth.

Credits: NextRUSH+ and its skins, particles and effects build on Proseka Rush,
https://github.com/hyeon2006/sonolus-pjsekai-js

## Layout

`<kind>/<name>/`, where the folder name is the Sonolus item name (players' settings point at it, so
don't rename one). Every folder has `thumbnail.png` and `resource.json`, plus:

| kind | files |
| --- | --- |
| `engine` | `EnginePlayData`, `EngineWatchData`, `EnginePreviewData`, `EngineTutorialData`, `EngineConfiguration` (gzip JSON), `EngineRom` (optional) |
| `skin` | `data` (gzip JSON), `texture` (PNG) |
| `particle` | `data` (gzip JSON), `texture` (PNG) |
| `effect` | `data` (gzip JSON), `audio` (zip) |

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
- `skin`: `engines` (engine names it's for, empty for any), `themes` (names in the default skin option),
  `locale` (`null` for any).
- `particle`: `engine_specific` (left out of the default particle option).
- `effect`: none.
