<!-- showcase:banner:start -->
<p align="center">
  <img src="docs/images/banner.png" alt="mcp-domains.home.complete.tech by CompleteTech LLC" width="100%">
</p>
<!-- showcase:banner:end -->

<!-- showcase:nav:start -->
**CompleteTech LLC Skills** · [All repositories](https://github.com/CompleteTech-Skills) · [Contributing](https://github.com/CompleteTech-Skills/.github/blob/main/CONTRIBUTING.md) · [Security](https://github.com/CompleteTech-Skills/.github/blob/main/SECURITY.md)
<!-- showcase:nav:end -->

<div align="center">

# Domain Suite MCP

<!-- showcase:badges:start -->
![Language Python](https://img.shields.io/badge/language-Python-1E3A8A)
![Type MCP server](https://img.shields.io/badge/type-MCP%20server-005ADD)
<!-- showcase:badges:end -->

<!-- showcase:tagline:start -->
<!-- showcase:tagline:generated sha256=40b2c3fceb5ea4cf03796cef5e6c846c1ae97ba25956dd8f060d8ca5a12922b1 -->
**Serve MCP tools for domain discovery, registrar comparison, heuristic scoring, and guarded domain registration.**
<!-- showcase:tagline:end -->

</div>

---

## About

TypeScript Model Context Protocol (MCP) server for domain discovery, registrar
comparison, heuristic scoring, and guarded domain registration.

## Install

```bash
npm install
```

## Quick Start

```bash
complete-tech-domain-suite --help
```

## Notes

### Setup

Use Node.js 22 or newer for the commands below.

```sh
npm ci
cp .env.example .env
npm run build
node --env-file=.env build/index.js
```

On PowerShell, use `Copy-Item .env.example .env`. Fill in credentials locally only
when a provider needs them. The server reads process environment variables;
`npm start` does not automatically load `.env`. For an MCP client, launch
`node` with arguments `--env-file=/absolute/path/to/.env` and
`/absolute/path/to/build/index.js`, or supply variables through the client's
environment configuration. Keep that client configuration private.

Public RDAP lookups and Porkbun TLD pricing work without registrar credentials.
Namecheap needs API access and an allowlisted client IP. Exact quotes and live
registration depend on provider permissions and API support. RDAP signals and
estimated prices are not guarantees of availability or checkout cost.

### Tools

- `discover_domain_options`: generate and rank candidates for a naming brief.
- `compare_domain_prices`: compare registrar quotes for one domain.
- `assess_domain_candidates`: rank an existing shortlist.
- `plan_domain_purchase`: prepare a purchase plan and confirmation phrase.
- `register_domain`: request guarded registration through Porkbun or Cloudflare.

`DOMAIN_PURCHASE_MODE` defaults to `disabled`. `manual` sends no registration
order; `live` enables billable registration attempts. Obtain explicit approval
for the exact domain, registrar, and price before registering. A confirmation
phrase is not authentication or a substitute for user consent.

### HTTP transport

```sh
node --env-file=.env build/server-http.js
```

The default endpoint is `http://127.0.0.1:3015/mcp`, with `/health` for status.
This transport has no built-in authentication and permits cross-origin requests.
Use it only in a trusted local environment. Any network deployment needs an
authenticated access layer and appropriate network controls, especially when
registrar credentials or live purchasing are enabled.

### Development and publication

```sh
npm run typecheck
npm run build
npm pack --dry-run
```

`npm run dev` and `npm run dev:http` run source with `tsx`; supply environment
variables explicitly. Source lives in `src/`, provider adapters in
`src/providers/`, and the optional agent workflow in `skills/domain-buyer/`.

For bulk English dictionary discovery, local zone comparisons, and ranked
`.com` and `.ai` inventories, see [Dictionary domain discovery](domain_discovery/README.md).

Git excludes credentials, local MCP configuration, private `research/` output,
builds, and dependency directories. The npm package uses an explicit file
allowlist. These controls do not remove files already tracked in Git: review
`git ls-files`, package contents, and all publishable history before release.
Keep private backups and research outside any source archive intended to share.
Run a secret scanner over both the current files and the complete Git history.

<!-- showcase:credit:start -->
<!-- generated-by: github-showcase-skill v=1.0.0 std=ct-std-v1 -->
<p align="center"><sub>README styled with <a href="https://github.com/CompleteTech-Skills/github-showcase-skill">github-showcase-skill</a> by CompleteTech LLC · <a href="https://github.com/CompleteTech-Skills/github-showcase-skill#quick-start">Get the skill</a></sub></p>
<!-- showcase:credit:end -->

<!-- showcase:footer:start -->
<p align="center">
  <a href="https://www.complete.tech">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/CompleteTech-Skills/github-showcase-skill/main/assets/brand/logo-dark.png">
      <img src="https://raw.githubusercontent.com/CompleteTech-Skills/github-showcase-skill/main/assets/brand/logo.png" alt="CompleteTech LLC" width="200">
    </picture>
  </a>
  <br>
  Built by <a href="https://www.complete.tech">CompleteTech LLC</a> · Innovation at Every Integration
</p>
<!-- showcase:footer:end -->
