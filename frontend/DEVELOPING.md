## Developing

Once you've created a project and installed dependencies with `npm install` (or `pnpm install` or `yarn`), start a development server:

```sh
npm run dev

# or start the server and open the app in a new browser tab
npm run dev -- --open
```

## Type checking and linting

`npm run check` (and `npm run check:watch`) uses the TypeScript 7 native compiler
via the `@typescript/native` npm alias and the Svelte content mapper.
The regular `typescript` dependency stays on version 6 for the legacy
JavaScript compiler API required by `typescript-eslint`. `npm run lint`
continues to run all existing ESLint rules. Once the ESLint toolchain supports
TypeScript 7 directly, remove the alias, `--tsgo` flags and the corresponding
Dependabot major-version exclusion. Keep the Svelte content mapper enabled.

## Building

To create a production version of your app:

```sh
npm run build
```

You can preview the production build with `npm run preview`.

> To deploy your app, you may need to install an [adapter](https://svelte.dev/docs/kit/adapters) for your target environment.

### dev

```sh
npx openapi-typescript http://localhost:8000/api/openapi.json \
  -o src/lib/api/schema.ts

```

## Releases (Commitizen + changelog)

Tworzenie commita konwencjonalnego (Commitizen):

```sh
npm run commit
```

Pierwszy release beta dla `0.3.4` (ustawia `0.3.4-beta.0`, generuje `CHANGELOG.md`, commit i tag):

```sh
npm run release:beta:first
```

Kolejny release beta (np. `0.3.4-beta.1`, `0.3.4-beta.2`):

```sh
npm run release:beta
```

Normalny release (bez prerelease):

```sh
npm run release
```

## Matching UI regression tests

Run `npx playwright install chromium` once, then `npm run test:matching`.
The browser tests cover BLIK and Allegro successive apply selections, terminal
job failures, expired/invalidated results and refresh failures. API responses and
authentication are mocked with synthetic data; no Firefly or Allegro connection
is required. The test runner starts its own Vite server on port 4173.

To use an existing Chromium installation, set
`PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/path/to/chromium`. Frontend CI installs
Chromium and runs the same tests after typecheck, lint and build.
