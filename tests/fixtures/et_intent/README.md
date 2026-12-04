# ET intent and source-selection request samples (ET-G01 / ET-G02)

These are the exact stdin bodies of the public `transcript_tool.py` command
after ET-G01 removed the per-request download gate. They contain no
`download_authorized` field: the command that asks for a transcript is the
collection intent, so the request no longer carries a permission word.

A downstream caller (filing-fetch) can replay any of them offline against the
same public entry:

```powershell
Get-Content tests/fixtures/et_intent/fetch_motley_fool.request.json -Raw |
  python transcript_tool.py --request-stdin --include-source-payload
```

| File | Entry | Provider | Notes |
|---|---|---|---|
| `fetch_motley_fool.request.json` | `--request-stdin` | `motley_fool` | the public free source; available in the default settings |
| `discover_motley_fool.request.json` | `--request-stdin --operation discover` | `motley_fool` | candidate metadata only, no body |
| `fetch_candidate_motley_fool.request.json` | `--request-stdin --operation fetch-candidate` | `motley_fool` | one body request for the bound candidate |
| `fetch_fmp.request.json` | `--request-stdin` | `fmp` | the paid source; still needs `FMP_API_KEY` in the process environment |

A legacy caller that still sends `download_authorized` keeps working: the
field is accepted and its value is ignored, true and false alike. The old
`--allow-download` switch is still accepted as a no-op.

To run the free source without it, use one of the three explicit switches —
`--no-motley-fool` (command line), `ET_MOTLEY_FOOL_ENABLED=0` (environment) or
`providers.motley_fool.enabled: false` (`config.yaml`). The command line wins
over the environment, the environment over the configuration file, and the
configuration file over the built-in default.
