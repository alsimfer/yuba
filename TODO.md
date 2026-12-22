# Yuba TODO

- [x] Pure-Python HCL2 + JSON parser (`ast_nodes.py`, `hcl_parser.py`)
- [x] Demand-driven static evaluator + 130+ OpenTofu functions + sensitivity scrubbing
- [x] Semantic link engine (`rules/aws.json`, `yuba.rules.json`, Internet node, Network view, `yuba.links.json` + `moved` + conflicts)
- [x] Remote module resolver (local, `.terraform/modules`, git/registry/archive with `--fetch` and path-traversal guards)
- [x] Diff engine (`yuba diff` across directories, tfvars, or git refs)
- [x] O(N) linear-time constraint-based hierarchical layout engine (verified to 100k nodes + 6 adversarial shapes)
- [x] Single-file offline HTML Canvas 2D UI + `yuba serve` persistence + SVG/PNG export + shareable URL hash
- [x] Hard Bar 1 (`make bar-tofu`), Hard Bar 2 (`make bar-layout`), `make prove`, `make remote`, `make corpus`, scenarios `1..10`
- [ ] First public release `v0.1.0`: tag pushed 2026-12-22, PyPI pending publisher and GitHub environment `pypi` are set up.
      Nothing was published as of 22:21 UTC: run 51181309188 got no `macos-15` runner (GitHub capacity).
      Retry with `gh run rerun 51181309188 -R alsimfer/yuba --failed`, then check PyPI and the GitHub release.
      If runners stay unavailable, make the macOS binary optional so it does not block PyPI.
- [ ] Optional future: GCP & Azure built-in semantic rulesets (`rules/gcp.json`, `rules/azure.json`)
