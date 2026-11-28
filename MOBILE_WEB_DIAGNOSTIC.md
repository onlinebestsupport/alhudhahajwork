# Mobile Web Diagnostic — Login and Passport Reader

## Observed live behavior

- The authenticated mobile screenshot showed the Passport Reader tab label but only the grey shell fallback panel.
- The sandbox browser reached `/admin/` but remained on the Flet loading screen; the browser console had no JavaScript error. The page loaded `python.js`, `flutter_bootstrap.js`, and `main.dart.mjs`, so this is not an HTML route failure.
- The admin shell catches tab-constructor exceptions and previously rendered a generic grey placeholder. The placeholder now includes the exception type.

## Confirmed code risks

1. `LoginView` made the mobile decision only once during construction. Flet web can report width `0` before the first frame, which selected the wrong layout. Unknown width is now treated as mobile-safe.
2. The username field could autofocus and open the mobile keyboard. Autofocus is now disabled for web login.
3. Text-labelled Flet buttons already provide web accessibility semantics, so the extra `Semantics` wrappers were removed from the Login and Home actions to avoid Flet 1.x web layout differences.
4. Passport Reader icons now use Flet 1.x-safe fallbacks. Constructor errors are surfaced in the tab placeholder and Railway logs.

## Official references

- [Flet accessibility](https://flet.dev/docs/cookbook/accessibility/): text-labelled buttons generate proper semantics; custom `Semantics` is for special cases.
- [Flet TextField](https://flet.dev/docs/controls/textfield/): `autofocus` selects the field as the initial focus and can trigger mobile keyboard behavior.
- [Flet Page](https://flet.dev/docs/controls/page/): Page exposes web/platform state and resize events.
- [Flet ResponsiveRow and mobile controls](https://flet.dev/blog/responsive-row-and-mobile-controls/): responsive breakpoints and scroll-aware mobile layouts are supported.

## Validation

- `python3 -m compileall -q core main.py` passed after the changes.
- Login construction checks should cover width `0`, 320–390px mobile, and desktop widths before deployment.

## Passport Reader scan failure — 2026-11-28

Railway logs confirmed the session reset was caused by `pytesseract.pytesseract.TesseractNotFoundError`: the Python wrapper was installed, but the `tesseract` executable was absent from `PATH`. The same scan also discovered duplicate durable and legacy paths for one PDF. The scanner now deduplicates those paths, runs OCR in a background task, and exposes a searchable traveler selector so normal use reads one traveler at a time.

The Railway build now includes a Dockerfile that installs `tesseract-ocr` and `poppler-utils`. The Nixpacks fallback also declares `tesseract4`, `poppler_utils`, `tesseract-ocr`, and `poppler-utils`. Startup logs emit `OCR_DEPENDENCY_CHECK` with the resolved executable paths.

The tab permission registry emits `TAB_PERMISSION_REGISTRY_CHECK`. A future tab whose permission is absent from `UsersTab.PERMISSION_CATALOG` will be reported as an error before access decisions are applied.

References:

- [Nixpacks configuration file](https://nixpacks.com/docs/configuration/file): supports `nixPkgs`, `aptPkgs`, phase commands, and array extension.
- [Nixpkgs tesseract4](https://mynixos.com/nixpkgs/package/tesseract4): provides the `bin/tesseract` executable.
- [Railway Railpack announcement](https://blog.railway.com/p/introducing-railpack): explains Railway's newer builder and why an explicit Dockerfile is used for system executables.
