import type { YubaModule, YubaNode } from "../types";

export interface ServiceIdentity {
  key: string;
  label: string;
}

export interface ServicePill {
  key: string;
  label: string;
  count: number;
  category: string;
}

const UPPER_ACRONYMS = new Set([
  "acm",
  "alb",
  "ami",
  "api",
  "arn",
  "asg",
  "athena",
  "cdk",
  "cdn",
  "cfn",
  "cgn",
  "db",
  "dlm",
  "dms",
  "dns",
  "dx",
  "ebs",
  "ec2",
  "ecr",
  "ecs",
  "efs",
  "eip",
  "eks",
  "elb",
  "emr",
  "es",
  "fsx",
  "gke",
  "iam",
  "igw",
  "iot",
  "k8s",
  "kms",
  "lb",
  "mq",
  "msk",
  "nat",
  "nlb",
  "oai",
  "org",
  "ram",
  "rds",
  "s3",
  "ses",
  "sfn",
  "sns",
  "sqs",
  "ssm",
  "sso",
  "sts",
  "tgw",
  "tls",
  "vpc",
  "vpn",
  "waf",
]);

/** First match wins: a more specific prefix must come before a shorter one. */
const AWS_PREFIX_RULES: ReadonlyArray<{ prefix: string; key: string; label: string }> = [
  { prefix: "aws_s3control_", key: "aws:s3", label: "S3" },
  { prefix: "aws_s3_", key: "aws:s3", label: "S3" },
  { prefix: "aws_iam_", key: "aws:iam", label: "IAM" },
  { prefix: "aws_ecrpublic_", key: "aws:ecr", label: "ECR" },
  { prefix: "aws_ecr_", key: "aws:ecr", label: "ECR" },
  { prefix: "aws_eks_", key: "aws:eks", label: "EKS" },
  { prefix: "aws_ecs_", key: "aws:ecs", label: "ECS" },
  { prefix: "aws_lambda_", key: "aws:lambda", label: "Lambda" },
  { prefix: "aws_cloudwatch_event_", key: "aws:events", label: "EventBridge" },
  { prefix: "aws_cloudwatch_", key: "aws:cloudwatch", label: "CloudWatch" },
  { prefix: "aws_kms_", key: "aws:kms", label: "KMS" },
  { prefix: "aws_route53", key: "aws:route53", label: "Route 53" },
  { prefix: "aws_rds_", key: "aws:rds", label: "RDS" },
  { prefix: "aws_db_", key: "aws:rds", label: "RDS" },
  { prefix: "aws_elasticache_", key: "aws:elasticache", label: "ElastiCache" },
  { prefix: "aws_dynamodb_", key: "aws:dynamodb", label: "DynamoDB" },
  { prefix: "aws_sqs_", key: "aws:sqs", label: "SQS" },
  { prefix: "aws_sns_", key: "aws:sns", label: "SNS" },
  { prefix: "aws_secretsmanager_", key: "aws:secretsmanager", label: "Secrets" },
  { prefix: "aws_ssm_", key: "aws:ssm", label: "SSM" },
  { prefix: "aws_acm_", key: "aws:acm", label: "ACM" },
  { prefix: "aws_cloudfront_", key: "aws:cloudfront", label: "CloudFront" },
  { prefix: "aws_codeartifact_", key: "aws:codeartifact", label: "CodeArtifact" },
  { prefix: "aws_apigatewayv2_", key: "aws:apigw", label: "API GW" },
  { prefix: "aws_api_gateway_", key: "aws:apigw", label: "API GW" },
  { prefix: "aws_alb", key: "aws:elb", label: "ALB / ELB" },
  { prefix: "aws_lb", key: "aws:elb", label: "ALB / ELB" },
  { prefix: "aws_elb", key: "aws:elb", label: "ALB / ELB" },
  { prefix: "aws_waf", key: "aws:waf", label: "WAF" },
  { prefix: "aws_efs_", key: "aws:efs", label: "EFS" },
  { prefix: "aws_backup_", key: "aws:backup", label: "Backup" },
  { prefix: "aws_cloudtrail", key: "aws:cloudtrail", label: "CloudTrail" },
  { prefix: "aws_eventbridge", key: "aws:events", label: "EventBridge" },
  { prefix: "aws_scheduler_", key: "aws:events", label: "EventBridge" },
  { prefix: "aws_ec2_transit_gateway", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_ec2_managed_prefix_list", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_vpc", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_default_vpc", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_subnet", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_default_subnet", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_route_table", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_default_route_table", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_route", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_internet_gateway", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_nat_gateway", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_eip", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_security_group", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_default_security_group", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_network_acl", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_default_network_acl", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_network_interface", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_flow_log", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_main_route_table_association", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_egress_only_internet_gateway", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_customer_gateway", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_vpn_", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_prefix_list", key: "aws:vpc", label: "VPC" },
  { prefix: "aws_instance", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_launch_", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_autoscaling_", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_ebs_", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_ec2_", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_ami", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_key_pair", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_volume_attachment", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_placement_group", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_spot_", key: "aws:ec2", label: "EC2" },
  { prefix: "aws_caller_identity", key: "aws:account", label: "AWS Account" },
  { prefix: "aws_partition", key: "aws:account", label: "AWS Account" },
  { prefix: "aws_region", key: "aws:account", label: "AWS Account" },
  { prefix: "aws_availability_zone", key: "aws:account", label: "AWS Account" },
  { prefix: "aws_default_tags", key: "aws:account", label: "AWS Account" },
  { prefix: "aws_service_principal", key: "aws:account", label: "AWS Account" },
  { prefix: "aws_ip_ranges", key: "aws:account", label: "AWS Account" },
  { prefix: "aws_load_balancer_", key: "aws:elb", label: "ALB / ELB" },
  { prefix: "aws_ses", key: "aws:ses", label: "SES" },
  { prefix: "aws_sfn_", key: "aws:sfn", label: "Step Functions" },
  { prefix: "aws_kinesis_firehose_", key: "aws:firehose", label: "Firehose" },
  { prefix: "aws_docdb", key: "aws:docdb", label: "DocumentDB" },
  { prefix: "aws_opensearch", key: "aws:opensearch", label: "OpenSearch" },
  { prefix: "aws_elasticsearch_", key: "aws:opensearch", label: "OpenSearch" },
  { prefix: "aws_elastic_beanstalk_", key: "aws:beanstalk", label: "Beanstalk" },
  { prefix: "aws_service_discovery_", key: "aws:cloudmap", label: "Cloud Map" },
  { prefix: "aws_dx_", key: "aws:dx", label: "Direct Connect" },
  { prefix: "aws_globalaccelerator_", key: "aws:globalaccelerator", label: "Global Accelerator" },
  { prefix: "aws_guardduty_", key: "aws:guardduty", label: "GuardDuty" },
  { prefix: "aws_securityhub_", key: "aws:securityhub", label: "Security Hub" },
  { prefix: "aws_ssoadmin_", key: "aws:sso", label: "Identity Center" },
  { prefix: "aws_identitystore_", key: "aws:sso", label: "Identity Center" },
  { prefix: "aws_xray_", key: "aws:xray", label: "X-Ray" },
  { prefix: "aws_cur_", key: "aws:cur", label: "Cost & Usage" },
];

function formatToken(token: string): string {
  const lower = token.toLowerCase();
  if (UPPER_ACRONYMS.has(lower)) return lower.toUpperCase();
  return lower.charAt(0).toUpperCase() + lower.slice(1);
}

/**
 * Identify the cloud/provider service for a Terraform resource in O(1).
 * Returns null for synthetic Internet cards so they stay pinned on the canvas.
 */
export function nodeService(node: YubaNode): ServiceIdentity | null {
  if (node.mode === "internet") return null;
  const rt = (node.resourceType || "").toLowerCase();
  if (!rt) return null;

  if (rt.startsWith("aws_")) {
    for (let i = 0; i < AWS_PREFIX_RULES.length; i++) {
      const rule = AWS_PREFIX_RULES[i];
      if (rt === rule.prefix || rt.startsWith(rule.prefix)) {
        return { key: rule.key, label: rule.label };
      }
    }
    const rest = rt.slice(4);
    const sep = rest.indexOf("_");
    const svc = sep === -1 ? rest : rest.slice(0, sep);
    return svc ? { key: `aws:${svc}`, label: formatToken(svc) } : { key: "aws:other", label: "AWS" };
  }

  const sep = rt.indexOf("_");
  if (sep > 0) {
    const provider = rt.slice(0, sep);
    const rest = rt.slice(sep + 1);
    const sep2 = rest.indexOf("_");
    const svc = sep2 === -1 ? rest : rest.slice(0, sep2);
    if (provider === "google" || provider === "azurerm") {
      return svc ? { key: `${provider}:${svc}`, label: formatToken(svc) } : { key: provider, label: formatToken(provider) };
    }
    if (provider === "kubernetes") return { key: "k8s", label: "Kubernetes" };
    return { key: provider, label: formatToken(provider) };
  }
  return { key: rt, label: formatToken(rt) };
}

/**
 * Services in the graph, largest count first, optionally only the top `maxPills`. O(N) plus sorting the services.
 */
export function prominentServices(nodes: YubaNode[], maxPills = Infinity): ServicePill[] {
  const buckets = new Map<string, { label: string; count: number; cats: Map<string, number> }>();
  for (let i = 0; i < nodes.length; i++) {
    const n = nodes[i];
    const svc = nodeService(n);
    if (!svc) continue;
    let entry = buckets.get(svc.key);
    if (!entry) {
      entry = { label: svc.label, count: 0, cats: new Map() };
      buckets.set(svc.key, entry);
    }
    entry.count++;
    const cat = n.category || "Other";
    entry.cats.set(cat, (entry.cats.get(cat) ?? 0) + 1);
  }

  const pills: ServicePill[] = [];
  for (const [key, entry] of buckets) {
    let topCat = "Other";
    let topCatCount = -1;
    for (const [cat, c] of entry.cats) {
      if (c > topCatCount) {
        topCatCount = c;
        topCat = cat;
      }
    }
    pills.push({ key, label: entry.label, count: entry.count, category: topCat });
  }

  pills.sort((a, b) => (b.count !== a.count ? b.count - a.count : a.label.localeCompare(b.label)));
  return pills.slice(0, maxPills);
}

/**
 * Filter nodes and empty non-placeholder modules when one or more service pills are toggled off.
 * Strictly O(N + M); zero allocation when `hiddenServices` is empty.
 */
export function filterGraphByServices(
  nodes: YubaNode[],
  modules: YubaModule[],
  hiddenServices: ReadonlySet<string>,
): { nodes: YubaNode[]; modules: YubaModule[] } {
  if (hiddenServices.size === 0) return { nodes, modules };

  const activeNodes: YubaNode[] = [];
  const activeModPaths = new Set<string>([""]);
  const keepWithAncestors = (path: string): void => {
    let mp = path;
    while (mp && !activeModPaths.has(mp)) {
      activeModPaths.add(mp);
      const idx = mp.lastIndexOf(".module.");
      mp = idx === -1 ? "" : mp.slice(0, idx);
    }
  };
  for (let i = 0; i < nodes.length; i++) {
    const n = nodes[i];
    const svc = nodeService(n);
    if (svc && hiddenServices.has(svc.key)) continue;
    activeNodes.push(n);
    keepWithAncestors(n.modulePath || "");
  }
  for (let i = 0; i < modules.length; i++) {
    if (modules[i].isPlaceholder) keepWithAncestors(modules[i].path);
  }

  const activeModules = modules.filter((m) => activeModPaths.has(m.path));
  return { nodes: activeNodes, modules: activeModules };
}

/**
 * Hidden services after a click on `key`. A solo click hides every other service in the graph, or shows
 * all again when `key` is already alone; `allKeys` must therefore list all services, not only the visible pills.
 */
export function toggleHiddenService(
  hidden: ReadonlySet<string>,
  allKeys: readonly string[],
  key: string,
  solo: boolean,
): Set<string> {
  if (solo) {
    const others = allKeys.filter((k) => k !== key);
    const alreadySolo = !hidden.has(key) && others.every((k) => hidden.has(k));
    return new Set(alreadySolo ? [] : others);
  }
  const next = new Set(hidden);
  if (!next.delete(key)) next.add(key);
  return next;
}

export interface NodeFocus {
  selectedNodeId: string | null;
  blastRadiusSourceId: string | null;
  linkDraftSourceId: string | null;
}

/** Drop each focused node on its own if its service is hidden; the others stay. */
export function pruneHiddenFocus(
  focus: NodeFocus,
  nodesById: ReadonlyMap<string, YubaNode>,
  hiddenServices: ReadonlySet<string>,
): NodeFocus {
  const keep = (id: string | null): string | null => {
    const node = id === null ? undefined : nodesById.get(id);
    const svc = node ? nodeService(node) : null;
    return svc && hiddenServices.has(svc.key) ? null : id;
  };
  return {
    selectedNodeId: keep(focus.selectedNodeId),
    blastRadiusSourceId: keep(focus.blastRadiusSourceId),
    linkDraftSourceId: keep(focus.linkDraftSourceId),
  };
}
