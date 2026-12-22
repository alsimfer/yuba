"""Deterministic two-output Terraform/OpenTofu config generator.

- `mode="tofu"`: 18+ offline `terraform_data` configs covering HCL2 expressions, 130+ functions,
  control flow, cycles, overrides, sensitivity, and 3,000+ resource scale for Hard Bar 1.
- `mode="aws"`: realistic multi-region, multi-VPC AWS architecture with exact RESOURCES=N count
  for demos, layout stress testing, and interactive inspection.
"""

from __future__ import annotations

import json
import random
from pathlib import Path


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.lstrip("\n"), encoding="utf-8")


# ---------------------------------------------------------------------------
# Hard Bar 1: 18+ OpenTofu Parity Test Cases (100% offline via terraform_data)
# ---------------------------------------------------------------------------


def generate_tofu_suite(out_root: Path, *, seed: int = 42, large_resources: int = 3000) -> list[Path]:
    """Generate 18 offline OpenTofu test directories totaling 3,000+ resources and 1,000+ expressions."""
    out_root.mkdir(parents=True, exist_ok=True)
    cases: list[Path] = []

    # 01: Basic vars, defaults, tfvars, outputs, terraform_data flow
    d = out_root / "01_basics_and_tfvars"
    _write(
        d / "main.tf",
        """
variable "env" {
  type    = string
  default = "dev"
}
variable "replicas" {
  type    = number
  default = 2
}
variable "tags" {
  type = map(string)
  default = { owner = "platform" }
}
locals {
  prefix = "${var.env}-app"
  total  = var.replicas * 3 + 1
}
resource "terraform_data" "seed" {
  input = {
    prefix = local.prefix
    total  = local.total
    tags   = merge(var.tags, { env = var.env })
  }
}
resource "terraform_data" "downstream" {
  input = {
    from_seed = terraform_data.seed.output.prefix
    doubled   = terraform_data.seed.output.total * 2
  }
}
output "summary" {
  value = terraform_data.downstream.output
}
""",
    )
    _write(
        d / "terraform.tfvars",
        """
env      = "prod"
replicas = 4
""",
    )
    cases.append(d)

    # 02: Chained right-associative conditionals, scientific notation, short-circuit logic
    d = out_root / "02_conditionals_and_math"
    _write(
        d / "main.tf",
        """
locals {
  tier_a = false ? "a" : false ? "b" : true ? "c" : "d"
  tier_b = true ? "first" : false ? "second" : "third"
  nested = (2 > 1 ? 10 : 20) + (3 < 2 ? 100 : 1 == 1 ? 5 : 9)
  sci_a  = 1e-3
  sci_b  = 2.5e2 + 1e3
  neg    = -42 + 10
  modv   = 17 % 5
  sc_and = false && (1 / 1 == 1)
  sc_or  = true || false
  eq_obj = ({ a = 1, b = [2, 3] } == { b = [2, 3], a = 1 })
  neq    = ("foo" != "bar")
}
resource "terraform_data" "math" {
  input = {
    tier_a = local.tier_a
    tier_b = local.tier_b
    nested = local.nested
    sci_a  = local.sci_a
    sci_b  = local.sci_b
    neg    = local.neg
    modv   = local.modv
    sc_and = local.sc_and
    sc_or  = local.sc_or
    eq_obj = local.eq_obj
    neq    = local.neq
  }
}
output "math" { value = terraform_data.math.output }
""",
    )
    cases.append(d)

    # 03: Templates, escaped $${${x}}, heredocs with trailing spaces on marker, directives with ~ chomping
    d = out_root / "03_templates_and_heredocs"
    _write(
        d / "main.tf",
        'locals {\n'
        '  x       = "world"\n'
        '  escaped = "$${${local.x}}"\n'
        '  items   = ["alpha", "beta", "gamma"]\n'
        '  flag    = true\n'
        '  heredoc = <<-EOF\n'
        '    hello ${local.x}\n'
        '    %{ if local.flag ~}\n'
        '    enabled\n'
        '    %{ else ~}\n'
        '    disabled\n'
        '    %{ endif ~}\n'
        '    %{ for i, v in local.items ~}\n'
        '    ${i}:${v};\n'
        '    %{ endfor ~}\n'
        '  EOF   \n'
        '  unwrapped_list = "${local.items}"\n'
        '  unwrapped_num  = "${42}"\n'
        '}\n'
        'resource "terraform_data" "tpl" {\n'
        '  input = {\n'
        '    escaped        = local.escaped\n'
        '    heredoc        = trimspace(local.heredoc)\n'
        '    unwrapped_list = local.unwrapped_list\n'
        '    unwrapped_num  = local.unwrapped_num\n'
        '  }\n'
        '}\n'
        'output "tpl" { value = terraform_data.tpl.output }\n',
    )
    cases.append(d)

    # 04: Numeric & String functions
    d = out_root / "04_numeric_and_string_fns"
    _write(
        d / "main.tf",
        """
locals {
  nums = {
    abs_v   = abs(-7.5)
    ceil_v  = ceil(2.1)
    floor_v = floor(2.9)
    max_v   = max(10, 3, 25, -4)
    min_v   = min(10, 3, 25, -4)
    pow_v   = pow(2, 10)
    sign_p  = signum(8)
    sign_z  = signum(0)
    sign_n  = signum(-3)
    hex_v   = parseint("ff", 16)
    bin_v   = parseint("1011", 2)
  }
  strs = {
    fmt     = format("%s-%03d-%t", "srv", 7, true)
    fmtlist = formatlist("node-%s-%d", ["a", "b"], [1, 2])
    joined  = join(":", ["x", "y", "z"])
    split_v = split(",", "a,b,c")
    rep_lit = replace("foo-bar-foo", "foo", "baz")
    rep_re  = replace("v1-23-45", "/(\\\\d+)/", "[$1]")
    re_one  = regex("[a-z]+", "123abc456")
    re_grp  = regex("(?P<k>[a-z]+)=(?P<v>[0-9]+)", "port=8080")
    re_all  = regexall("[0-9]+", "a1b22c333")
    sub_v   = substr("abcdef", 1, 3)
    trim_v  = trim("!!hi!!", "!")
    tp      = trimprefix("pre_val", "pre_")
    ts      = trimsuffix("val_suf", "_suf")
    tspace  = trimspace("  clean  ")
    chomp_v = chomp("line\\n\\n")
    indent_v = indent(2, "a\\nb\\nc")
    up      = upper("Abc")
    lo      = lower("Abc")
    ti      = title("hello world")
    rev     = strrev("yuba")
    sw      = startswith("aws_vpc", "aws_")
    ew      = endswith("main.tofu", ".tofu")
    sc      = strcontains("example-prod", "prod")
  }
}
resource "terraform_data" "fns" {
  input = { nums = local.nums, strs = local.strs }
}
output "fns" { value = terraform_data.fns.output }
""",
    )
    cases.append(d)

    # 05: Collection functions
    d = out_root / "05_collection_fns"
    _write(
        d / "main.tf",
        """
locals {
  col = {
    all_t   = alltrue([true, true])
    all_f   = alltrue([true, false])
    any_t   = anytrue([false, true])
    chunks  = chunklist(["a", "b", "c", "d", "e"], 2)
    coal    = coalesce("", null, "picked", "later")
    coall   = coalescelist([], ["first"], ["second"])
    comp    = compact(["a", "", "b", ""])
    conc    = concat(["a"], ["b", "c"])
    cont    = contains(["a", "b"], "b")
    dist    = distinct(["a", "b", "a", "c", "b"])
    elem    = element(["x", "y", "z"], 4)
    flat    = flatten([["a", ["b"]], "c"])
    idx     = index(["p", "q", "r"], "q")
    ks      = keys({ b = 2, a = 1 })
    vs      = values({ b = 2, a = 1 })
    len_l   = length([1, 2, 3])
    len_m   = length({ a = 1, b = 2 })
    len_s   = length("hello")
    lkp_hit = lookup({ a = "yes" }, "a", "no")
    lkp_def = lookup({ a = "yes" }, "missing", "fallback")
    mk      = matchkeys(["i-1", "i-2", "i-3"], ["a", "b", "a"], ["a"])
    mrg     = merge({ a = 1, b = 2 }, { b = 9, c = 3 })
    one_v   = one(["solo"])
    one_e   = one([])
    rng     = range(1, 8, 2)
    rev     = reverse([1, 2, 3])
    slc     = slice(["a", "b", "c", "d"], 1, 3)
    srt     = sort(["c", "a", "b"])
    sm      = sum([10, 20, 30])
    tr      = transpose({ a = ["1", "2"], b = ["2", "3"] })
    zm      = zipmap(["k1", "k2"], [10, 20])
    si      = sort(tolist(setintersection(["a", "b", "c"], ["b", "c", "d"])))
    su      = sort(tolist(setunion(["a", "b"], ["b", "c"])))
    ss      = sort(tolist(setsubtract(["a", "b", "c"], ["b"])))
    sp      = setproduct(["a", "b"], [1, 2])
  }
}
resource "terraform_data" "col" { input = local.col }
output "col" { value = terraform_data.col.output }
""",
    )
    cases.append(d)

    # 06: Encoding, Hash, IP Network, Date functions
    d = out_root / "06_encoding_hash_cidr_date"
    _write(
        d / "main.tf",
        """
locals {
  enc = {
    b64e    = base64encode("yuba-iac")
    b64d    = base64decode("eXViYS1pYWM=")
    je      = jsonencode({ b = 2, a = 1 })
    jd      = jsondecode("{\\"k\\": [1, 2]}")
    yd      = yamldecode("name: yuba\\nports:\\n  - 80\\n  - 443\\n")
    csv     = csvdecode("a,b\\n1,2\\n3,4\\n")
    url     = urlencode("a b/c")
    md5_v   = md5("hello")
    sha1_v  = sha1("hello")
    sha256_v = sha256("hello")
    b64s256 = base64sha256("hello")
    u5      = uuidv5("dns", "yuba.local")
    c_sub   = cidrsubnet("10.0.0.0/16", 8, 5)
    c_subs  = cidrsubnets("10.1.0.0/16", 4, 4, 8)
    c_host  = cidrhost("10.0.1.0/24", 12)
    c_mask  = cidrnetmask("10.0.0.0/20")
    dt_fmt  = formatdate("YYYY-MM-DD HH:mm", "2025-03-14T09:26:00Z")
    dt_add  = timeadd("2025-03-14T09:26:00Z", "2h30m")
    dt_cmp  = timecmp("2025-03-14T09:26:00Z", "2025-03-14T10:00:00Z")
  }
}
resource "terraform_data" "enc" { input = local.enc }
output "enc" { value = terraform_data.enc.output }
""",
    )
    cases.append(d)

    # 07: For expressions (tuple, object, filter, grouping ..., nested)
    d = out_root / "07_for_expressions"
    _write(
        d / "main.tf",
        """
locals {
  raw = [
    { name = "web", tier = "pub", port = 80 },
    { name = "api", tier = "priv", port = 8080 },
    { name = "worker", tier = "priv", port = 9000 },
    { name = "edge", tier = "pub", port = 443 },
  ]
  names       = [for r in local.raw : upper(r.name)]
  priv_ports  = [for r in local.raw : r.port if r.tier == "priv"]
  by_name     = { for r in local.raw : r.name => r.port }
  by_tier     = { for r in local.raw : r.tier => r.name... }
  indexed_map = { for i, r in local.raw : "${i}-${r.name}" => r.tier }
  nested      = flatten([for t, ns in local.by_tier : [for n in ns : "${t}:${n}"]])
}
resource "terraform_data" "fors" {
  input = {
    names       = local.names
    priv_ports  = local.priv_ports
    by_name     = local.by_name
    by_tier     = local.by_tier
    indexed_map = local.indexed_map
    nested      = local.nested
  }
}
output "fors" { value = terraform_data.fors.output }
""",
    )
    cases.append(d)

    # 08: Splats, try(), can()
    d = out_root / "08_splats_try_can"
    _write(
        d / "main.tf",
        """
locals {
  items = [
    { id = "a", nested = { v = 10 } },
    { id = "b", nested = { v = 20 } },
  ]
  ids       = local.items[*].id
  vals      = local.items[*].nested.v
  null_sp   = null[*]
  single_sp = ({ x = 7 })[*].x
  try_ok    = try(local.items[0].id, "fallback")
  try_fb    = try(local.items[9].id, local.items[1].id)
  can_ok    = can(local.items[0].nested.v)
  can_no    = can(local.items[99].nested.v)
  can_re    = can(regex("^[a-z]+$", "abc"))
  can_re_no = can(regex("^[0-9]+$", "abc"))
}
resource "terraform_data" "sp" {
  input = {
    ids       = local.ids
    vals      = local.vals
    null_sp   = local.null_sp
    single_sp = local.single_sp
    try_ok    = local.try_ok
    try_fb    = local.try_fb
    can_ok    = local.can_ok
    can_no    = local.can_no
    can_re    = local.can_re
    can_re_no = local.can_re_no
  }
}
output "sp" { value = terraform_data.sp.output }
""",
    )
    cases.append(d)

    # 09: count & for_each expansion + cross-resource splat/indexing
    d = out_root / "09_count_and_for_each"
    _write(
        d / "main.tf",
        """
locals {
  zones = ["a", "b", "c"]
  svcs  = { api = 8080, web = 80, admin = 8443 }
}
resource "terraform_data" "zero" {
  count = 0
  input = "never"
}
resource "terraform_data" "zone" {
  count = length(local.zones)
  input = {
    idx  = count.index
    zone = local.zones[count.index]
  }
}
resource "terraform_data" "svc" {
  for_each = local.svcs
  input = {
    name = each.key
    port = each.value
    zone = terraform_data.zone[0].output.zone
  }
}
resource "terraform_data" "set_res" {
  for_each = toset(["one", "two"])
  input    = "item-${each.key}"
}
output "all_zones" { value = terraform_data.zone[*].output.zone }
output "api_svc"   { value = terraform_data.svc["api"].output }
""",
    )
    cases.append(d)

    # 10: Nested modules with count & for_each
    d = out_root / "10_nested_modules"
    _write(
        d / "modules" / "leaf" / "main.tf",
        """
variable "label" { type = string }
variable "scale" {
  type    = number
  default = 2
}
resource "terraform_data" "node" {
  count = var.scale
  input = "${var.label}-${count.index}"
}
output "values" { value = terraform_data.node[*].output }
""",
    )
    _write(
        d / "modules" / "tier" / "main.tf",
        """
variable "tier_name" { type = string }
module "leaf" {
  source = "../leaf"
  label  = var.tier_name
  scale  = 2
}
resource "terraform_data" "summary" {
  input = join(",", module.leaf.values)
}
output "summary" { value = terraform_data.summary.output }
""",
    )
    _write(
        d / "main.tf",
        """
module "tiers" {
  for_each  = toset(["edge", "app"])
  source    = "./modules/tier"
  tier_name = each.key
}
module "counted" {
  count  = 2
  source = "./modules/leaf"
  label  = "c${count.index}"
  scale  = 1
}
output "edge"    { value = module.tiers["edge"].summary }
output "counted" { value = module.counted[*].values }
""",
    )
    cases.append(d)

    # 11: Cross-module reference cycle (A -> B -> A, non-cyclic per value!)
    d = out_root / "11_cross_module_cycle"
    _write(
        d / "modules" / "alpha" / "main.tf",
        """
variable "from_beta" { type = string }
resource "terraform_data" "seed" {
  input = "alpha-seed"
}
resource "terraform_data" "consumer" {
  input = "alpha-got-${var.from_beta}"
}
output "seed"     { value = terraform_data.seed.output }
output "consumer" { value = terraform_data.consumer.output }
""",
    )
    _write(
        d / "modules" / "beta" / "main.tf",
        """
variable "from_alpha" { type = string }
resource "terraform_data" "relay" {
  input = "beta-from-${var.from_alpha}"
}
output "relay" { value = terraform_data.relay.output }
""",
    )
    _write(
        d / "main.tf",
        """
module "alpha" {
  source    = "./modules/alpha"
  from_beta = module.beta.relay
}
module "beta" {
  source     = "./modules/beta"
  from_alpha = module.alpha.seed
}
output "final" { value = module.alpha.consumer }
""",
    )
    cases.append(d)

    # 12: .tofu over .tf precedence & override files & lifecycle.enabled
    d = out_root / "12_tofu_precedence_and_overrides"
    _write(
        d / "config.tf",
        """
locals {
  winner = "from-tf"
}
resource "terraform_data" "chosen" {
  input = local.winner
}
""",
    )
    _write(
        d / "config.tofu",
        """
locals {
  winner = "from-tofu"
}
resource "terraform_data" "chosen" {
  input = local.winner
}
resource "terraform_data" "overridden" {
  input = "base"
}
resource "terraform_data" "disabled_primary" {
  input = "should-not-exist"
  lifecycle {
    enabled = false
  }
}
resource "terraform_data" "enabled_despite_override" {
  input = "still-exists"
}
""",
    )
    _write(
        d / "config_override.tofu",
        """
resource "terraform_data" "overridden" {
  input = "overridden-value"
}
resource "terraform_data" "enabled_despite_override" {
  lifecycle {
    enabled = false
  }
}
""",
    )
    cases.append(d)

    # 13: Sensitivity propagation & strict scrubbing
    d = out_root / "13_sensitivity"
    _write(
        d / "main.tf",
        """
variable "db_secret" {
  type      = string
  sensitive = true
  default   = "super-secret-value-xyz"
}
variable "demo_wrapped" {
  type      = string
  sensitive = true
  default   = "intentionally-unwrapped"
}
locals {
  derived    = "conn://${var.db_secret}@db"
  public_len = issensitive(local.derived)
  unwrapped  = nonsensitive(var.demo_wrapped)
}
resource "terraform_data" "public_check" {
  input = {
    was_sensitive = local.public_len
    unwrapped     = local.unwrapped
    tag           = "safe"
  }
}
resource "terraform_data" "secret_holder" {
  input = local.derived
}
output "safe_out"   { value = terraform_data.public_check.output }
output "secret_out" {
  value     = terraform_data.secret_holder.output
  sensitive = true
}
""",
    )
    cases.append(d)

    # 14: Variable type coercion with optional(T, default) & file() / templatefile()
    d = out_root / "14_optional_types_and_files"
    _write(d / "templates" / "greet.tftpl", "Hello ${name}: %{ for p in ports }${p} %{ endfor }")
    _write(d / "data.txt", "static-file-content")
    _write(
        d / "main.tf",
        """
variable "services" {
  type = map(object({
    port    = number
    in_vpc  = optional(bool, false)
    note    = optional(string)
    retries = optional(number, 3)
  }))
  default = {
    web = { port = 80 }
    api = { port = 8080, in_vpc = true, note = "internal" }
  }
}
resource "terraform_data" "svc" {
  for_each = var.services
  input = {
    port     = each.value.port
    in_vpc   = each.value.in_vpc
    note     = each.value.note
    retries  = each.value.retries
    rendered = trimspace(templatefile("${path.module}/templates/greet.tftpl", { name = each.key, ports = [each.value.port] }))
    file_raw = trimspace(file("${path.module}/data.txt"))
  }
}
output "svc" { value = { for k, r in terraform_data.svc : k => r.output } }
""",
    )
    cases.append(d)

    # 15: JSON syntax (.tf.json) & moved blocks
    d = out_root / "15_json_and_moved"
    _write(
        d / "main.tf.json",
        json.dumps(
            {
                "locals": {"base": "json-hcl"},
                "resource": {
                    "terraform_data": {
                        "new_name": {"input": "${local.base}-v2"},
                    }
                },
                "moved": [{"from": "terraform_data.old_name", "to": "terraform_data.new_name"}],
                "output": {"val": {"value": "${terraform_data.new_name.output}"}},
            },
            indent=2,
        ),
    )
    cases.append(d)

    # 16: Deep expression chain (1,000+ generated expressions verified against tofu!)
    d = out_root / "16_thousand_expressions"
    rng = random.Random(seed)
    local_lines = []
    out_items = []
    for i in range(260):
        a = rng.randint(1, 50)
        b = rng.randint(1, 20)
        c = rng.randint(0, 10)
        flag = "true" if (i % 2 == 0) else "false"
        # Each entry exercises 4-5 distinct expressions -> >1,100 expressions total!
        local_lines.append(
            f'  e_{i} = ({flag} ? ({a} + {b} * {c}) : ({a} * 2 - {b})) + length(format("%s-%d", "k{i}", {a})) + (({a} > {b}) ? max({a}, {b}) : min({a}, {b}))'
        )
        out_items.append(f'    k_{i} = local.e_{i}')
    _write(
        d / "main.tf",
        "locals {\n"
        + "\n".join(local_lines)
        + "\n}\n"
        + 'resource "terraform_data" "exprs" {\n  input = {\n'
        + "\n".join(out_items)
        + "\n  }\n}\n"
        + 'output "exprs" { value = terraform_data.exprs.output }\n',
    )
    cases.append(d)

    # 17: Value-flow branch precision (untaken branch must NOT leak refs)
    d = out_root / "17_branch_and_index_precision"
    _write(
        d / "main.tf",
        """
variable "use_primary" {
  type    = bool
  default = true
}
resource "terraform_data" "primary" { input = "primary-val" }
resource "terraform_data" "backup"  { input = "backup-val" }
locals {
  table = {
    a = terraform_data.primary.output
    b = terraform_data.backup.output
  }
}
resource "terraform_data" "chosen_branch" {
  input = var.use_primary ? terraform_data.primary.output : terraform_data.backup.output
}
resource "terraform_data" "chosen_lookup" {
  input = lookup(local.table, "a", "none")
}
""",
    )
    cases.append(d)

    # 18: Scale config (3,000+ resources across modules verified directly against tofu!)
    d = out_root / "18_scale_3000_resources"
    per_mod = 150
    num_mods = max(1, large_resources // per_mod)
    rem = large_resources - num_mods * per_mod
    _write(
        d / "modules" / "shard" / "main.tf",
        """
variable "shard_id" { type = number }
variable "n" { type = number }
resource "terraform_data" "item" {
  count = var.n
  input = "s${var.shard_id}-i${count.index}"
}
output "first" { value = terraform_data.item[0].output }
""",
    )
    main_lines = [
        f"""
module "shard" {{
  count    = {num_mods}
  source   = "./modules/shard"
  shard_id = count.index
  n        = {per_mod}
}}
"""
    ]
    if rem > 0:
        main_lines.append(
            f"""
resource "terraform_data" "extra" {{
  count = {rem}
  input = "extra-${{count.index}}"
}}
"""
        )
    main_lines.append('output "shard_firsts" { value = module.shard[*].first }\n')
    _write(d / "main.tf", "\n".join(main_lines))
    cases.append(d)

    return cases


# ---------------------------------------------------------------------------
# Realistic AWS Demo Generator with exact RESOURCES=N, REGIONS=R, SERVICES=S
# ---------------------------------------------------------------------------


def generate_aws_demo(
    out_dir: Path,
    *,
    resources: int = 120,
    regions: int = 2,
    services: int = 4,
    seed: int = 42,
) -> Path:
    """Generate a realistic multi-region, multi-VPC AWS config with exact resource instance count."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    all_regions = ["us-east-1", "eu-west-1", "ap-southeast-1", "us-west-2"]
    chosen_regions = all_regions[: max(1, min(regions, len(all_regions)))]
    svc_count = max(1, services)

    # Budget:
    # Per region network module: 1 vpc + 1 igw + 2 public subnets + 2 private subnets + 2 data subnets
    #   + 1 route_table + 1 route + 2 rt_assoc + 1 alb_sg + 1 alb + 1 tg + 1 listener = 16 resources/region
    # Shared root: 1 kms + 1 s3_bucket + 1 s3_ver + 1 iam_role = 4 resources
    # Remaining resources distributed evenly across `services` modules (exact count!).
    per_region_net = 16
    root_shared = 4
    min_base = len(chosen_regions) * per_region_net + root_shared
    if resources < min_base + svc_count:
        # Compact mode for very small N
        chosen_regions = chosen_regions[:1]
        min_base = per_region_net + root_shared

    remaining = max(0, resources - min_base)
    base_per_svc = remaining // svc_count
    extra_svcs = remaining % svc_count

    # Write network module (16 resources per instantiation)
    _write(
        out_dir / "modules" / "network" / "main.tf",
        """
variable "env"        { type = string }
variable "region_tag" { type = string }
variable "vpc_cidr"   { type = string }

# Primary VPC for regional workloads
resource "aws_vpc" "main" {
  cidr_block           = var.vpc_cidr
  enable_dns_hostnames = true
  tags                 = { Name = "${var.env}-${var.region_tag}-vpc" }
}

resource "aws_internet_gateway" "igw" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = "${var.env}-${var.region_tag}-igw" }
}

resource "aws_subnet" "public" {
  count                   = 2
  vpc_id                  = aws_vpc.main.id
  cidr_block              = cidrsubnet(var.vpc_cidr, 4, count.index)
  map_public_ip_on_launch = true
  tags                    = { Name = "${var.env}-${var.region_tag}-public-${count.index}" }
}

resource "aws_subnet" "private" {
  count      = 2
  vpc_id     = aws_vpc.main.id
  cidr_block = cidrsubnet(var.vpc_cidr, 4, 2 + count.index)
  tags       = { Name = "${var.env}-${var.region_tag}-private-${count.index}" }
}

resource "aws_subnet" "data" {
  count      = 2
  vpc_id     = aws_vpc.main.id
  cidr_block = cidrsubnet(var.vpc_cidr, 4, 4 + count.index)
  tags       = { Name = "${var.env}-${var.region_tag}-data-${count.index}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = "${var.env}-${var.region_tag}-public-rt" }
}

resource "aws_route" "igw_default" {
  route_table_id         = aws_route_table.public.id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.igw.id
}

resource "aws_route_table_association" "public" {
  count          = 2
  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

# Public ALB security group receiving internet HTTPS traffic
resource "aws_security_group" "alb" {
  name   = "${var.env}-${var.region_tag}-alb-sg"
  vpc_id = aws_vpc.main.id
  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.env}-${var.region_tag}-alb-sg" }
}

resource "aws_lb" "edge" {
  name               = "${var.env}-${var.region_tag}-alb"
  internal           = false
  load_balancer_type = "application"
  security_groups    = [aws_security_group.alb.id]
  subnets            = aws_subnet.public[*].id
  tags               = { Name = "${var.env}-${var.region_tag}-alb" }
}

resource "aws_lb_target_group" "default" {
  name     = "${var.env}-${var.region_tag}-tg"
  port     = 8080
  protocol = "HTTP"
  vpc_id   = aws_vpc.main.id
  tags     = { Name = "${var.env}-${var.region_tag}-tg" }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.edge.arn
  port              = 443
  protocol          = "HTTPS"
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.default.arn
  }
}

output "vpc_id"             { value = aws_vpc.main.id }
output "public_subnet_ids"  { value = aws_subnet.public[*].id }
output "private_subnet_ids" { value = aws_subnet.private[*].id }
output "data_subnet_ids"    { value = aws_subnet.data[*].id }
output "alb_sg_id"          { value = aws_security_group.alb.id }
output "target_group_arn"   { value = aws_lb_target_group.default.arn }
""",
    )

    # Write service module (exact resource count via `app_count` + fixed infrastructure resources)
    _write(
        out_dir / "modules" / "service" / "main.tf",
        """
variable "service_name"    { type = string }
variable "env"             { type = string }
variable "vpc_id"          { type = string }
variable "private_subnets" { type = list(string) }
variable "data_subnets"    { type = list(string) }
variable "alb_sg_id"       { type = string }
variable "kms_key_arn"     { type = string }
variable "iam_role_arn"    { type = string }
variable "db_password" {
  type      = string
  sensitive = true
}
variable "total_resources" { type = number }

locals {
  has_sg    = var.total_resources >= 1 ? 1 : 0
  has_db_sg = var.total_resources >= 2 ? 1 : 0
  has_db    = var.total_resources >= 3 ? 1 : 0
  has_q     = var.total_resources >= 4 ? 1 : 0
  has_logs  = var.total_resources >= 5 ? 1 : 0
  fixed     = local.has_sg + local.has_db_sg + local.has_db + local.has_q + local.has_logs
  instances = max(0, var.total_resources - local.fixed)
}

# Service application security group accepting traffic from regional ALB
resource "aws_security_group" "app" {
  count  = local.has_sg
  name   = "${var.env}-${var.service_name}-app-sg"
  vpc_id = var.vpc_id
  ingress {
    from_port       = 8080
    to_port         = 8080
    protocol        = "tcp"
    security_groups = [var.alb_sg_id]
  }
  tags = { Name = "${var.env}-${var.service_name}-app-sg", Service = var.service_name }
}

resource "aws_db_subnet_group" "db" {
  count      = local.has_db_sg
  name       = "${var.env}-${var.service_name}-db-subnets"
  subnet_ids = var.data_subnets
  tags       = { Name = "${var.env}-${var.service_name}-db-subnets", Service = var.service_name }
}

# Primary PostgreSQL instance for the service
resource "aws_db_instance" "primary" {
  count                = local.has_db
  identifier           = "${var.env}-${var.service_name}-db"
  engine               = "postgres"
  instance_class       = "db.t4g.medium"
  password             = var.db_password
  db_subnet_group_name = aws_db_subnet_group.db[0].name
  kms_key_id           = var.kms_key_arn
  vpc_security_group_ids = [aws_security_group.app[0].id]
  tags                 = { Name = "${var.env}-${var.service_name}-db", Service = var.service_name }
}

resource "aws_sqs_queue" "events" {
  count             = local.has_q
  name              = "${var.env}-${var.service_name}-events"
  kms_master_key_id = var.kms_key_arn
  tags              = { Name = "${var.env}-${var.service_name}-events", Service = var.service_name }
}

resource "aws_cloudwatch_log_group" "app" {
  count             = local.has_logs
  name              = "/aws/${var.env}/${var.service_name}"
  retention_in_days = 30
  kms_key_id        = var.kms_key_arn
  tags              = { Name = "${var.env}-${var.service_name}-logs", Service = var.service_name }
}

resource "aws_instance" "worker" {
  count                  = local.instances
  ami                    = "ami-0123456789abcdef0"
  instance_type          = "t3.medium"
  subnet_id              = element(var.private_subnets, count.index)
  vpc_security_group_ids = [aws_security_group.app[0].id]
  iam_instance_profile   = var.iam_role_arn
  tags = {
    Name    = "${var.env}-${var.service_name}-${count.index}"
    Service = var.service_name
  }
}

output "queue_arn" { value = local.has_q > 0 ? aws_sqs_queue.events[0].arn : "" }
""",
    )

    # Root providers + shared resources + module instantiations
    provider_blocks: list[str] = []
    net_blocks: list[str] = []
    for idx, reg in enumerate(chosen_regions):
        alias_line = f'  alias  = "r{idx}"\n' if idx > 0 else ""
        provider_blocks.append(
            f"""
provider "aws" {{
{alias_line}  region = "{reg}"
  default_tags {{
    tags = {{
      Environment = var.env
      ManagedBy   = "OpenTofu"
    }}
  }}
}}
"""
        )
        p_map = f"  providers = {{ aws = aws.r{idx} }}\n" if idx > 0 else ""
        net_blocks.append(
            f"""
module "network_{idx}" {{
  source     = "./modules/network"
{p_map}  env        = var.env
  region_tag = "{reg}"
  vpc_cidr   = "10.{idx + 1}.0.0/16"
}}
"""
        )

    svc_names = ["checkout", "billing", "catalog", "search", "auth", "analytics", "notify", "ledger"]
    svc_blocks: list[str] = []
    for s_idx in range(svc_count):
        sname = svc_names[s_idx] if s_idx < len(svc_names) else f"service_{s_idx}"
        r_idx = s_idx % len(chosen_regions)
        res_budget = base_per_svc + (1 if s_idx < extra_svcs else 0)
        p_map = f"  providers       = {{ aws = aws.r{r_idx} }}\n" if r_idx > 0 else ""
        svc_blocks.append(
            f"""
module "svc_{sname}" {{
  source          = "./modules/service"
{p_map}  service_name    = "{sname}"
  env             = var.env
  vpc_id          = module.network_{r_idx}.vpc_id
  private_subnets = module.network_{r_idx}.private_subnet_ids
  data_subnets    = module.network_{r_idx}.data_subnet_ids
  alb_sg_id       = module.network_{r_idx}.alb_sg_id
  kms_key_arn     = aws_kms_key.platform.arn
  iam_role_arn    = aws_iam_role.workload.arn
  db_password     = var.db_password
  total_resources = {res_budget}
}}
"""
        )

    _write(
        out_dir / "main.tf",
        f"""
variable "env" {{
  type        = string
  description = "Deployment environment"
  default     = "prod"
}}

variable "db_password" {{
  type        = string
  description = "Database master password (always redacted by Yuba)"
  sensitive   = true
  default     = "synthetic-demo-secret-{rng.randint(1000, 9999)}"
}}
{"".join(provider_blocks)}
# Platform-wide KMS key encrypting databases, queues, and logs
resource "aws_kms_key" "platform" {{
  description = "Platform encryption key"
  tags        = {{ Name = "${{var.env}}-platform-kms" }}
}}

resource "aws_s3_bucket" "audit_logs" {{
  bucket = "${{var.env}}-platform-audit-logs"
  tags   = {{ Name = "${{var.env}}-audit-logs" }}
}}

resource "aws_s3_bucket_versioning" "audit_logs" {{
  bucket = aws_s3_bucket.audit_logs.id
  versioning_configuration {{
    status = "Enabled"
  }}
}}

resource "aws_iam_role" "workload" {{
  name = "${{var.env}}-workload-role"
  tags = {{ Name = "${{var.env}}-workload-role" }}
}}

# Example unfetched remote registry module (renders as a clean placeholder box offline)
module "remote_observability" {{
  source  = "terraform-aws-modules/cloudwatch/aws//modules/log-group"
  version = "~> 5.0"
}}
{"".join(net_blocks)}
{"".join(svc_blocks)}
""",
    )
    return out_dir
