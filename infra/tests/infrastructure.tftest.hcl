mock_provider "aws" {
  override_resource {
    target = aws_iam_role.idle_stop
    values = { arn = "arn:aws:iam::111122223333:role/minecraft-test-idle-stop" }
  }

  override_resource {
    target = aws_sns_topic.idle_stop_alerts
    values = { arn = "arn:aws:sns:us-west-2:111122223333:minecraft-test-idle-stop-alerts" }
  }

  override_resource {
    target = aws_lambda_function.idle_stop
    values = { arn = "arn:aws:lambda:us-west-2:111122223333:function:minecraft-test-idle-stop" }
  }

  override_resource {
    target = aws_cloudwatch_event_rule.idle_stop
    values = { arn = "arn:aws:events:us-west-2:111122223333:rule/minecraft-test-idle-stop" }
  }

  override_resource {
    target = aws_iam_role.launcher
    values = { arn = "arn:aws:iam::111122223333:role/minecraft-test-dev-launcher" }
  }

  override_resource {
    target = aws_sns_topic.launcher_alerts
    values = { arn = "arn:aws:sns:us-west-2:111122223333:minecraft-test-dev-launcher-alerts" }
  }

  override_resource {
    target = aws_lambda_function.launcher
    values = { arn = "arn:aws:lambda:us-west-2:111122223333:function:minecraft-test-dev-launcher" }
  }
}

run "additional_creative_listener_and_backup_namespace" {
  command = plan
  variables {
    bedrock_transport = "both"
    additional_game_ingress = {
      creative_java    = { protocol = "tcp", port = 25566 }
      creative_bedrock = { protocol = "udp", port = 19134 }
    }
  }
  assert {
    condition     = length(aws_vpc_security_group_ingress_rule.game) == 6 && aws_vpc_security_group_ingress_rule.game["creative_java"].ip_protocol == "tcp" && aws_vpc_security_group_ingress_rule.game["creative_java"].from_port == 25566 && aws_vpc_security_group_ingress_rule.game["creative_bedrock"].ip_protocol == "udp" && aws_vpc_security_group_ingress_rule.game["creative_bedrock"].from_port == 19134
    error_message = "Creative must use its own Java/RakNet listeners without replacing the existing bindings."
  }
  assert {
    condition     = toset(jsondecode(aws_iam_role_policy.backups.policy).Statement[0].Condition.StringLike["s3:prefix"]) == toset(["instances/survival/*", "instances/creative/*", "instances/adventure/*"])
    error_message = "Each world must have its own authorized backup namespace."
  }
}

run "raknet_only_preserves_java_and_web_without_nethernet_rules" {
  command = plan
  variables {
    bedrock_transport = "raknet"
  }
  assert {
    condition     = toset(keys(aws_vpc_security_group_ingress_rule.game)) == toset(["java", "bedrock"]) && toset([for rule in aws_vpc_security_group_ingress_rule.game : "${rule.ip_protocol}:${rule.from_port}:${rule.to_port}"]) == toset(["tcp:25565:25565", "udp:19132:19132"]) && alltrue([for rule in aws_vpc_security_group_ingress_rule.game : rule.cidr_ipv4 == "0.0.0.0/0" && rule.security_group_id == aws_security_group.host.id])
    error_message = "RakNet must retain exactly Java TCP 25565 and Bedrock UDP 19132, with no signaling, WebRTC, SSH or RCON ingress."
  }
  assert {
    condition     = length(aws_vpc_security_group_egress_rule.webrtc) == 0 && toset([for rule in aws_vpc_security_group_egress_rule.web : "${rule.ip_protocol}:${rule.from_port}:${rule.to_port}"]) == toset(["tcp:80:80", "tcp:443:443"]) && alltrue([for rule in aws_vpc_security_group_egress_rule.web : rule.cidr_ipv4 == "0.0.0.0/0" && rule.security_group_id == aws_security_group.host.id])
    error_message = "RakNet must omit ICE UDP egress and preserve the existing TCP 80/443 package, AWS and SSM egress."
  }
}

run "raknet_keeps_independent_creative_listeners" {
  command = plan
  variables {
    bedrock_transport = "raknet"
    additional_game_ingress = {
      creative_java    = { protocol = "tcp", port = 25566 }
      creative_bedrock = { protocol = "udp", port = 19134 }
    }
  }
  assert {
    condition     = toset(keys(aws_vpc_security_group_ingress_rule.game)) == toset(["java", "bedrock", "creative_java", "creative_bedrock"]) && toset([for rule in aws_vpc_security_group_ingress_rule.game : "${rule.ip_protocol}:${rule.from_port}:${rule.to_port}"]) == toset(["tcp:25565:25565", "udp:19132:19132", "tcp:25566:25566", "udp:19134:19134"]) && length(aws_vpc_security_group_egress_rule.webrtc) == 0
    error_message = "RakNet must preserve both instances' separate Java/Bedrock listeners without introducing NetherNet rules."
  }
}

run "refuse_unknown_bedrock_transport" {
  command = plan
  variables {
    bedrock_transport = "nethernet"
  }
  expect_failures = [var.bedrock_transport]
}

run "refuse_duplicate_additional_game_listener_with_raknet" {
  command = plan
  variables {
    bedrock_transport       = "raknet"
    additional_game_ingress = { duplicate_java = { protocol = "tcp", port = 25565 } }
  }
  expect_failures = [var.additional_game_ingress]
}

run "refuse_rcon_as_additional_game_listener_with_raknet" {
  command = plan
  variables {
    bedrock_transport       = "raknet"
    additional_game_ingress = { rcon = { protocol = "tcp", port = 25575 } }
  }
  expect_failures = [var.additional_game_ingress]
}

run "refuse_reserved_nethernet_name_with_raknet" {
  command = plan
  variables {
    bedrock_transport       = "raknet"
    additional_game_ingress = { signaling = { protocol = "tcp", port = 19134 } }
  }
  expect_failures = [var.additional_game_ingress]
}

run "refuse_duplicate_creative_protocol_port_with_raknet" {
  command = plan
  variables {
    bedrock_transport = "raknet"
    additional_game_ingress = {
      creative_java = { protocol = "tcp", port = 25566 }
      duplicate     = { protocol = "tcp", port = 25566 }
    }
  }
  expect_failures = [var.additional_game_ingress]
}

run "refuse_duplicate_additional_game_listener" {
  command = plan
  variables {
    additional_game_ingress = { duplicate_java = { protocol = "tcp", port = 25565 } }
  }
  expect_failures = [var.additional_game_ingress]
}

run "refuse_rcon_as_additional_game_listener" {
  command = plan
  variables {
    additional_game_ingress = { rcon = { protocol = "tcp", port = 25575 } }
  }
  expect_failures = [var.additional_game_ingress]
}

variables {
  account_id                    = "111122223333"
  operator_role_arn             = "arn:aws:iam::111122223333:role/minecraft-operator"
  environment                   = "test"
  resource_prefix               = "minecraft-test"
  availability_zone             = "us-west-2a"
  ami_id                        = "ami-0123456789abcdef0"
  ami_owner_account_id          = "099720109477"
  backup_bucket_name            = "minecraft-test-example-backups"
  budget_notification_email     = "operator@example.invalid"
  host_permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-host-boundary"
  public_hostname               = "mc.example.com"
  cloudflare_zone_id            = "0123456789abcdef0123456789abcdef"
}

run "backups_remain_private_and_completed_points_do_not_age_out" {
  command = plan

  assert {
    condition     = !aws_s3_bucket.backups.force_destroy && aws_s3_bucket_public_access_block.backups.block_public_acls && aws_s3_bucket_public_access_block.backups.block_public_policy && aws_s3_bucket_public_access_block.backups.ignore_public_acls && aws_s3_bucket_public_access_block.backups.restrict_public_buckets
    error_message = "Backup storage must reject public access and refuse automatic object deletion."
  }

  assert {
    condition     = one(aws_s3_bucket_server_side_encryption_configuration.backups.rule).apply_server_side_encryption_by_default[0].sse_algorithm == "AES256" && aws_s3_bucket_versioning.backups.versioning_configuration[0].status == "Enabled" && aws_s3_bucket_ownership_controls.backups.rule[0].object_ownership == "BucketOwnerEnforced"
    error_message = "Backups must be encrypted and versioned with ACLs disabled."
  }

  assert {
    condition     = aws_s3_bucket_lifecycle_configuration.backups.rule[0].noncurrent_version_expiration[0].noncurrent_days == 14 && aws_s3_bucket_lifecycle_configuration.backups.rule[0].abort_incomplete_multipart_upload[0].days_after_initiation == 1 && length(aws_s3_bucket_lifecycle_configuration.backups.rule[0].expiration) == 0
    error_message = "Only superseded versions and incomplete uploads expire; current completed recovery points must survive idle periods."
  }

  assert {
    condition = toset([for rule in aws_s3_bucket_lifecycle_configuration.backups.rule : jsonencode({ id = rule.id, prefix = rule.filter[0].prefix, days = try(rule.expiration[0].days, 0), markers = try(rule.expiration[0].expired_object_delete_marker, false) }) if length(rule.expiration) > 0]) == toset(flatten([
      for world in ["survival", "creative", "adventure"] : [
        jsonencode({ id = "expire-${world}-goal-readings", prefix = "instances/${world}/readings/", days = 120, markers = false }),
        jsonencode({ id = "clear-${world}-goal-reading-delete-markers", prefix = "instances/${world}/readings/", days = 0, markers = true }),
      ]
    ]))
    error_message = "Only each world's goal readings expire (120 days, then their delete markers); no archive, Crafty or other key has an expiry."
  }

  assert {
    condition     = jsondecode(aws_s3_bucket_policy.backups.policy).Statement[0].Effect == "Deny" && jsondecode(aws_s3_bucket_policy.backups.policy).Statement[0].Condition.Bool["aws:SecureTransport"] == "false"
    error_message = "Backup access must require TLS."
  }
}

run "host_credentials_only_manage_named_backups_and_ssm_channels" {
  command = plan

  assert {
    condition     = jsondecode(aws_iam_role.host.assume_role_policy).Statement == [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" } }]
    error_message = "Only EC2 may assume the host role for temporary instance-profile credentials."
  }

  assert {
    condition     = aws_iam_role.host.permissions_boundary == var.host_permissions_boundary_arn
    error_message = "The host role must carry the administrator-owned permissions boundary that caps any operator-written policy."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.backups.policy).Statement[1].Resource == ["arn:aws:s3:::minecraft-test-example-backups/instances/survival/*", "arn:aws:s3:::minecraft-test-example-backups/instances/creative/*", "arn:aws:s3:::minecraft-test-example-backups/instances/adventure/*"] && toset(jsondecode(aws_iam_role_policy.backups.policy).Statement[1].Action) == toset(["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"])
    error_message = "The hosts may manage current objects only in the worlds' backup namespaces, without deleting retained versions or managing buckets."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.backups.policy).Statement[0].Condition.StringLike["s3:prefix"] == ["instances/survival/*", "instances/creative/*", "instances/adventure/*"] && jsondecode(aws_iam_role_policy.backups.policy).Statement[0].Action == ["s3:ListBucket"]
    error_message = "Backup listing must be restricted to the worlds' prefixes, and the retired family host's namespace is no longer granted."
  }

  assert {
    condition     = toset(jsondecode(aws_iam_role_policy.ssm.policy).Statement[0].Action) == toset(["ssm:UpdateInstanceInformation", "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel"]) && jsondecode(aws_iam_role_policy.ssm.policy).Statement[0].Resource == "*"
    error_message = "The wildcard host permissions must be limited to SSM registration and channel operations, with no parameter, IAM, EC2, or state access."
  }

  assert {
    condition     = length(jsondecode(aws_iam_role_policy.ssm.policy).Statement) == 1 && length(jsondecode(aws_iam_role_policy.backups.policy).Statement) == 3 && jsondecode(aws_iam_role_policy.backups.policy).Statement[2].Action == ["s3:GetBucketLocation"] && jsondecode(aws_iam_role_policy.backups.policy).Statement[2].Resource == ["arn:aws:s3:::minecraft-test-example-backups"] && jsondecode(aws_iam_role_policy.backups.policy).Statement[0].Resource == ["arn:aws:s3:::minecraft-test-example-backups"]
    error_message = "No additional host permissions may bypass the reviewed SSM and named-backup scopes."
  }
}

run "game_only_ingress_and_ssm_only_administration" {
  command = plan

  assert {
    condition     = length(aws_vpc_security_group_egress_rule.webrtc) == 1 && aws_vpc_security_group_egress_rule.webrtc[0].ip_protocol == "udp" && aws_vpc_security_group_egress_rule.webrtc[0].from_port == 1 && aws_vpc_security_group_egress_rule.webrtc[0].to_port == 65535 && aws_vpc_security_group_egress_rule.webrtc[0].cidr_ipv4 == "0.0.0.0/0" && aws_vpc_security_group_egress_rule.webrtc[0].security_group_id == aws_security_group.host.id
    error_message = "The full ICE agent needs UDP egress to arbitrary client/NAT candidate ports, with no extra TCP egress."
  }

  assert {
    condition     = length(aws_vpc_security_group_ingress_rule.game) == 4 && aws_vpc_security_group_ingress_rule.game["java"].ip_protocol == "tcp" && aws_vpc_security_group_ingress_rule.game["java"].from_port == 25565 && aws_vpc_security_group_ingress_rule.game["java"].to_port == 25565 && aws_vpc_security_group_ingress_rule.game["bedrock"].ip_protocol == "udp" && aws_vpc_security_group_ingress_rule.game["bedrock"].from_port == 19132 && aws_vpc_security_group_ingress_rule.game["bedrock"].to_port == 19132 && aws_vpc_security_group_ingress_rule.game["signaling"].ip_protocol == "tcp" && aws_vpc_security_group_ingress_rule.game["signaling"].from_port == 19132 && aws_vpc_security_group_ingress_rule.game["signaling"].to_port == 19132 && aws_vpc_security_group_ingress_rule.game["webrtc"].ip_protocol == "udp" && aws_vpc_security_group_ingress_rule.game["webrtc"].from_port == 19133 && aws_vpc_security_group_ingress_rule.game["webrtc"].to_port == 19133 && alltrue([for rule in aws_vpc_security_group_ingress_rule.game : rule.cidr_ipv4 == "0.0.0.0/0" && rule.security_group_id == aws_security_group.host.id])
    error_message = "Only Java TCP 25565, RakNet UDP 19132, signaling TCP 19132 and WebRTC UDP 19133 may accept inbound connections; SSH and RCON must remain closed."
  }

  assert {
    condition     = alltrue([for host in aws_instance.world : host.metadata_options[0].http_tokens == "required" && host.metadata_options[0].http_put_response_hop_limit == 1 && host.metadata_options[0].instance_metadata_tags == "disabled"])
    error_message = "Host credentials must require IMDSv2 and must not be exposed through an extra container-network hop."
  }

  assert {
    condition     = !aws_subnet.public.map_public_ip_on_launch && alltrue([for host in aws_instance.world : host.associate_public_ip_address]) && aws_route.internet.destination_cidr_block == "0.0.0.0/0"
    error_message = "Only a world host may take a public IPv4 address, assigned at launch and on each start, with a public internet route."
  }
}

run "budget_notifies_on_account_cost_and_output_describes_only_the_worlds" {
  command = plan

  assert {
    condition     = aws_budgets_budget.monthly.budget_type == "COST" && aws_budgets_budget.monthly.limit_amount == "25" && aws_budgets_budget.monthly.limit_unit == "USD" && aws_budgets_budget.monthly.time_unit == "MONTHLY" && one(aws_budgets_budget.monthly.notification).notification_type == "ACTUAL" && one(aws_budgets_budget.monthly.notification).threshold == 100
    error_message = "The default monthly account budget must notify at $25 actual cost."
  }

  assert {
    condition     = output.deployment.schema_version == 3 && output.deployment.region == "us-west-2" && output.deployment.mount_path == "/srv/minecraft" && length(setintersection(toset(keys(output.deployment)), toset(["host_id", "data_volume_id", "data_volume_size_gib", "data_filesystem_uuid", "instances"]))) == 0
    error_message = "The private deployment contract must describe only the world hosts: nothing of the retired family host or its data disk."
  }

  assert {
    condition     = output.deployment.public_hostname == "mc.example.com" && output.deployment.cloudflare_zone_id == "0123456789abcdef0123456789abcdef" && !contains(keys(output.deployment), "elastic_ip") && !contains(keys(output.deployment), "elastic_ip_id")
    error_message = "The private deployment contract must name the hostname and zone the operator command updates, and no Elastic IP."
  }
}

run "reject_an_operator_role_in_another_account" {
  command = plan
  variables {
    operator_role_arn = "arn:aws:iam::999900001111:role/minecraft-operator"
  }
  expect_failures = [var.operator_role_arn]
}

run "reject_a_host_permissions_boundary_in_another_account" {
  command = plan
  variables {
    host_permissions_boundary_arn = "arn:aws:iam::999900001111:policy/minecraft-host-boundary"
  }
  expect_failures = [var.host_permissions_boundary_arn]
}

run "reject_a_host_permissions_boundary_that_is_not_a_managed_policy" {
  command = plan
  variables {
    host_permissions_boundary_arn = "arn:aws:iam::111122223333:role/minecraft-host-boundary"
  }
  expect_failures = [var.host_permissions_boundary_arn]
}

run "reject_a_host_permissions_boundary_named_inside_the_resource_prefix" {
  command = plan
  variables {
    host_permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-test-host-boundary"
  }
  expect_failures = [var.host_permissions_boundary_arn]
}

run "reject_a_host_permissions_boundary_whose_path_hides_a_prefixed_name" {
  command = plan
  variables {
    host_permissions_boundary_arn = "arn:aws:iam::111122223333:policy/boundaries/Minecraft-Test-Boundary"
  }
  expect_failures = [var.host_permissions_boundary_arn]
}

run "reject_availability_zone_outside_region" {
  command = plan
  variables {
    availability_zone = "us-east-1a"
  }
  expect_failures = [var.availability_zone]
}

run "idle_stop_is_absent_unless_configured" {
  command = plan

  assert {
    condition     = length(aws_lambda_function.idle_stop) == 0 && length(aws_iam_role.idle_stop) == 0 && length(aws_cloudwatch_event_rule.idle_stop) == 0 && length(aws_cloudwatch_event_target.idle_stop) == 0 && length(aws_ssm_parameter.world_idle_stop_state) == 0 && length(aws_sns_topic.idle_stop_alerts) == 0
    error_message = "The idle stop must deploy nothing until its package is configured."
  }
}

run "idle_stop_drains_and_stops_only_the_world_hosts" {
  command = plan

  variables {
    idle_stop = { package_path = "tests/fixtures/idle-stop.placeholder" }
  }

  override_resource {
    target = aws_instance.world
    values = { id = "i-0fedcba9876543210" }
  }

  assert {
    condition     = jsondecode(aws_iam_role.idle_stop[0].assume_role_policy).Statement == [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
    error_message = "Only Lambda may assume the idle-stop role."
  }

  assert {
    condition     = aws_iam_role.idle_stop[0].permissions_boundary == null
    error_message = "No boundary is applied unless one is configured."
  }

  assert {
    condition = toset([for statement in jsondecode(aws_iam_role_policy.idle_stop[0].policy).Statement : jsonencode(statement)]) == toset([
      jsonencode({ Sid = "ObserveHost", Effect = "Allow", Action = ["ec2:DescribeInstances"], Resource = "*" }),
      jsonencode({ Sid = "StopOnlyWorldHosts", Effect = "Allow", Action = ["ec2:StopInstances"], Resource = ["arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210"] }),
      jsonencode({ Sid = "DrainOnlyWorldHostsWithShellDocument", Effect = "Allow", Action = ["ssm:SendCommand"], Resource = ["arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ssm:us-west-2::document/AWS-RunShellScript"] }),
      jsonencode({ Sid = "FollowDrain", Effect = "Allow", Action = ["ssm:GetCommandInvocation"], Resource = "*" }),
      jsonencode({ Sid = "OwnStateOnly", Effect = "Allow", Action = ["ssm:GetParameter", "ssm:PutParameter"], Resource = ["arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/idle-stop/worlds/survival/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/idle-stop/worlds/creative/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/idle-stop/worlds/adventure/state"] }),
      jsonencode({ Sid = "ReadOnlyCloudflareToken", Effect = "Allow", Action = ["ssm:GetParameter"], Resource = ["arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/cloudflare-token"] }),
      jsonencode({ Sid = "DecryptTokenThroughSsmOnly", Effect = "Allow", Action = ["kms:Decrypt"], Resource = ["arn:aws:kms:us-west-2:111122223333:key/*"], Condition = { StringEquals = { "kms:ViaService" = "ssm.us-west-2.amazonaws.com" }, "ForAnyValue:StringEquals" = { "kms:ResourceAliases" = "alias/aws/ssm" } } }),
      jsonencode({ Sid = "OwnLogsOnly", Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = ["arn:aws:logs:us-west-2:111122223333:log-group:/aws/lambda/minecraft-test-idle-stop:*"] }),
    ])
    error_message = "The idle stop may stop and drain only the world hosts, and touch only its own per-world state and logs."
  }

  assert {
    condition     = toset(keys(aws_lambda_function.idle_stop[0].environment[0].variables)) == toset(["WORLDS", "CLOUDFLARE_ZONE_ID", "CLOUDFLARE_TOKEN_PARAMETER", "IDLE_MINUTES"]) && aws_lambda_function.idle_stop[0].environment[0].variables["CLOUDFLARE_ZONE_ID"] == "0123456789abcdef0123456789abcdef" && aws_lambda_function.idle_stop[0].environment[0].variables["CLOUDFLARE_TOKEN_PARAMETER"] == "/minecraft-test/launcher/cloudflare-token" && aws_lambda_function.idle_stop[0].environment[0].variables["IDLE_MINUTES"] == "30"
    error_message = "The function must take the worlds, the zone, the token's parameter and a 30-minute default, and nothing else."
  }

  assert {
    condition = jsondecode(aws_lambda_function.idle_stop[0].environment[0].variables["WORLDS"]) == {
      adventure = { host_id = "i-0fedcba9876543210", hostname = "adventure.mc.example.com", launcher_state_parameter = "", idle_stop_state_parameter = "/minecraft-test/idle-stop/worlds/adventure/state" }
      creative  = { host_id = "i-0fedcba9876543210", hostname = "creative.mc.example.com", launcher_state_parameter = "", idle_stop_state_parameter = "/minecraft-test/idle-stop/worlds/creative/state" }
      survival  = { host_id = "i-0fedcba9876543210", hostname = "survival.mc.example.com", launcher_state_parameter = "", idle_stop_state_parameter = "/minecraft-test/idle-stop/worlds/survival/state" }
    }
    error_message = "WORLDS must give each world's host, address and idle-stop record, and no launcher record while the launcher is not deployed."
  }

  assert {
    condition     = aws_lambda_function.idle_stop[0].architectures == tolist(["arm64"]) && aws_lambda_function.idle_stop[0].runtime == "provided.al2023" && aws_lambda_function.idle_stop[0].timeout == 60
    error_message = "The function must run the Go ARM64 bootstrap with a 60-second timeout, well inside its five-minute schedule."
  }

  assert {
    condition     = aws_cloudwatch_event_rule.idle_stop[0].schedule_expression == "rate(5 minutes)" && aws_lambda_permission.idle_stop[0].principal == "events.amazonaws.com"
    error_message = "Only the five-minute schedule may invoke the idle check."
  }

  assert {
    condition     = { for id, target in aws_cloudwatch_event_target.idle_stop : id => jsondecode(target.input) } == { adventure = { world = "adventure" }, creative = { world = "creative" }, survival = { world = "survival" } } && alltrue([for target in aws_cloudwatch_event_target.idle_stop : target.rule == "minecraft-test-idle-stop"])
    error_message = "The one schedule must check each world with its own target, told which world it is for."
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.idle_stop_errors[0].metric_name == "Errors" && aws_cloudwatch_metric_alarm.idle_stop_errors[0].treat_missing_data == "notBreaching" && aws_sns_topic_subscription.idle_stop_alerts[0].protocol == "email" && aws_sns_topic_subscription.idle_stop_alerts[0].endpoint == "operator@example.invalid"
    error_message = "A failing or blocked idle stop must email the private budget recipient."
  }

  assert {
    condition     = { for id, parameter in aws_ssm_parameter.world_idle_stop_state : id => "${parameter.type} ${parameter.name} ${parameter.value}" } == { adventure = "String /minecraft-test/idle-stop/worlds/adventure/state {}", creative = "String /minecraft-test/idle-stop/worlds/creative/state {}", survival = "String /minecraft-test/idle-stop/worlds/survival/state {}" } && aws_cloudwatch_log_group.idle_stop[0].retention_in_days == 14
    error_message = "Each world's state must be a plain parameter of its own and logs must expire."
  }
}

run "reject_idle_stop_threshold_out_of_range" {
  command = plan
  variables {
    idle_stop = { package_path = "tests/fixtures/idle-stop.placeholder", idle_minutes = 5 }
  }
  expect_failures = [var.idle_stop]
}

run "idle_stop_role_takes_a_configured_boundary" {
  command = plan
  variables {
    idle_stop = { package_path = "tests/fixtures/idle-stop.placeholder", permissions_boundary_arn = "arn:aws:iam::111122223333:policy/idle-stop-boundary" }
  }

  assert {
    condition     = aws_iam_role.idle_stop[0].permissions_boundary == "arn:aws:iam::111122223333:policy/idle-stop-boundary"
    error_message = "A configured boundary must cap the idle-stop role."
  }
}

run "reject_idle_stop_boundary_in_another_account" {
  command = plan
  variables {
    idle_stop = { package_path = "tests/fixtures/idle-stop.placeholder", permissions_boundary_arn = "arn:aws:iam::444455556666:policy/idle-stop-boundary" }
  }
  expect_failures = [var.idle_stop]
}

run "reject_a_public_hostname_given_as_a_url" {
  command = plan
  variables {
    public_hostname = "https://mc.example.com"
  }
  expect_failures = [var.public_hostname]
}

run "reject_a_public_hostname_without_a_domain" {
  command = plan
  variables {
    public_hostname = "mc"
  }
  expect_failures = [var.public_hostname]
}

run "reject_an_uppercase_public_hostname" {
  command = plan
  variables {
    public_hostname = "MC.example.com"
  }
  expect_failures = [var.public_hostname]
}

run "reject_an_overlong_public_hostname" {
  command = plan
  variables {
    public_hostname = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  expect_failures = [var.public_hostname]
}

run "reject_an_ip_address_as_public_hostname" {
  command = plan
  variables {
    public_hostname = "192.0.2.1"
  }
  expect_failures = [var.public_hostname]
}

run "reject_a_malformed_cloudflare_zone_id" {
  command = plan
  variables {
    cloudflare_zone_id = "0123456789ABCDEF0123456789ABCDEF"
  }
  expect_failures = [var.cloudflare_zone_id]
}

run "each_manifest_world_gets_its_own_host_without_a_data_disk" {
  command = plan

  assert {
    condition     = toset(keys(aws_instance.world)) == toset([for world in jsondecode(file("${path.module}/../runtime/crafty/server.json")).worlds : world.id]) && toset(keys(aws_instance.world)) == toset(["adventure", "creative", "survival"])
    error_message = "Each world of the pinned server content must get one host of its own."
  }

  assert {
    condition     = { for id, host in aws_instance.world : id => host.tags } == { adventure = tomap({ Name = "minecraft-test-adventure", World = "adventure", Purpose = "replaceable-host" }), creative = tomap({ Name = "minecraft-test-creative", World = "creative", Purpose = "replaceable-host" }), survival = tomap({ Name = "minecraft-test-survival", World = "survival", Purpose = "replaceable-host" }) }
    error_message = "A world host must be named and tagged for its world."
  }

  assert {
    condition     = alltrue([for id, host in aws_instance.world : host.instance_type == "m9g.large" && host.instance_initiated_shutdown_behavior == "stop" && host.user_data_replace_on_change && host.associate_public_ip_address && host.availability_zone == "us-west-2a" && host.root_block_device[0].encrypted && host.root_block_device[0].volume_type == "gp3" && host.root_block_device[0].volume_size == var.world_root_volume_gib && var.world_root_volume_gib == 20 && host.root_block_device[0].delete_on_termination && host.root_block_device[0].tags == tomap({ Name = "minecraft-test-${id}-root", Purpose = "replaceable-root" })])
    error_message = "A world lives on its host's encrypted root disk, 20 GiB by default, and a host that powers itself off after its setup must stop, not terminate."
  }

  assert {
    condition     = alltrue([for host in aws_instance.world : host.metadata_options[0].http_tokens == "required" && host.metadata_options[0].http_put_response_hop_limit == 1 && host.metadata_options[0].instance_metadata_tags == "disabled" && host.iam_instance_profile == "minecraft-test-host"])
    error_message = "A world host must take the shared host instance profile and require IMDSv2 without an extra hop."
  }

  assert {
    condition = alltrue([for id, host in aws_instance.world : host.user_data_base64 == base64gzip(templatefile("${path.module}/../scripts/world-bootstrap.sh.tftpl", {
      aws_cli_script_base64 = filebase64("${path.module}/../scripts/install_aws_cli.sh")
      world_id              = id
      backup_bucket         = "minecraft-test-example-backups"
      region                = "us-west-2"
    })) && length(host.user_data_base64) < 12000]) && var.world_host_generation == 1
    error_message = "At the default generation a world host's user data must carry only its world, the bucket, the region and the AWS CLI installer, well inside EC2's 16 KiB."
  }

  assert {
    condition     = aws_iam_instance_profile.host.name == "minecraft-test-host" && aws_iam_role.host.name == "minecraft-test-host" && aws_security_group.host.name == "minecraft-test-host"
    error_message = "The world hosts keep the shared host role, instance profile and security group under their existing names."
  }

  assert {
    condition     = { for id, world in output.deployment.worlds : id => "${world.hostname} ${world.backup_prefix}" } == { adventure = "adventure.mc.example.com instances/adventure/", creative = "creative.mc.example.com instances/creative/", survival = "survival.mc.example.com instances/survival/" }
    error_message = "The private deployment contract must give each world's address and backup prefix beside its host."
  }
}

run "a_configured_disk_size_reaches_every_world_host" {
  command = plan
  variables {
    world_root_volume_gib = 32
  }
  assert {
    condition     = length(aws_instance.world) == 3 && alltrue([for host in aws_instance.world : host.root_block_device[0].volume_size == 32])
    error_message = "Every world host's root disk must take the configured size."
  }
}

run "reject_a_world_disk_smaller_than_the_ami_snapshot" {
  command = plan
  variables {
    world_root_volume_gib = 7
  }
  expect_failures = [var.world_root_volume_gib]
}

run "reject_a_world_disk_over_64_gib" {
  command = plan
  variables {
    world_root_volume_gib = 65
  }
  expect_failures = [var.world_root_volume_gib]
}

run "reject_a_fractional_world_disk" {
  command = plan
  variables {
    world_root_volume_gib = 12.5
  }
  expect_failures = [var.world_root_volume_gib]
}

run "a_raised_generation_adds_one_comment_to_every_world_hosts_user_data" {
  command = plan
  variables {
    world_host_generation = 2
  }
  assert {
    condition = length(aws_instance.world) == 3 && alltrue([for id, host in aws_instance.world : host.user_data_replace_on_change && host.user_data_base64 == base64gzip(join("", [templatefile("${path.module}/../scripts/world-bootstrap.sh.tftpl", {
      aws_cli_script_base64 = filebase64("${path.module}/../scripts/install_aws_cli.sh")
      world_id              = id
      backup_bucket         = "minecraft-test-example-backups"
      region                = "us-west-2"
    }), "# World host generation 2\n"]))])
    error_message = "Generation 2 must change every world host's user data, which replaces the host, and add only a comment line."
  }
}

run "each_generation_gives_every_world_host_different_user_data" {
  command = plan
  variables {
    world_host_generation = 3
  }
  assert {
    condition = length(aws_instance.world) == 3 && alltrue([for id, host in aws_instance.world : host.user_data_base64 == base64gzip(join("", [templatefile("${path.module}/../scripts/world-bootstrap.sh.tftpl", {
      aws_cli_script_base64 = filebase64("${path.module}/../scripts/install_aws_cli.sh")
      world_id              = id
      backup_bucket         = "minecraft-test-example-backups"
      region                = "us-west-2"
    }), "# World host generation 3\n"]))])
    error_message = "The user data must name the generation itself, or raising it a second time would replace nothing."
  }
}

run "reject_a_world_host_generation_below_one" {
  command = plan
  variables {
    world_host_generation = 0
  }
  expect_failures = [var.world_host_generation]
}

run "reject_a_fractional_world_host_generation" {
  command = plan
  variables {
    world_host_generation = 1.5
  }
  expect_failures = [var.world_host_generation]
}

run "launcher_is_absent_unless_configured" {
  command = plan

  assert {
    condition     = length(aws_lambda_function.launcher) == 0 && length(aws_iam_role.launcher) == 0 && length(aws_lambda_function_url.launcher) == 0 && length(aws_lambda_permission.launcher_url) == 0 && length(aws_ssm_parameter.world_launcher_state) == 0 && length(aws_ssm_parameter.launcher_mods) == 0 && length(aws_ssm_parameter.launcher_allowlist) == 0 && length(aws_ssm_parameter.launcher_operators) == 0 && length(output.launchers) == 0
    error_message = "The launcher must deploy nothing until its package is configured."
  }
}

run "launcher_starts_only_the_world_hosts_for_only_the_site" {
  command = plan

  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
  }

  override_resource {
    target = aws_instance.world
    values = { id = "i-0fedcba9876543210" }
  }

  assert {
    condition     = jsondecode(aws_iam_role.launcher["dev"].assume_role_policy).Statement == [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }] && aws_iam_role.launcher["dev"].permissions_boundary == "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary"
    error_message = "Only Lambda may assume the launcher role, inside the administrator's launcher boundary."
  }

  assert {
    condition = toset([for statement in jsondecode(aws_iam_role_policy.launcher["dev"].policy).Statement : jsonencode(statement)]) == toset([
      jsonencode({ Sid = "ObserveHost", Effect = "Allow", Action = ["ec2:DescribeInstances"], Resource = "*" }),
      jsonencode({ Sid = "StartOnlyWorldHosts", Effect = "Allow", Action = ["ec2:StartInstances"], Resource = ["arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210"] }),
      jsonencode({ Sid = "StopOnlyWorldHosts", Effect = "Allow", Action = ["ec2:StopInstances"], Resource = ["arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210"] }),
      jsonencode({ Sid = "StartGameOnlyOnWorldHostsWithShellDocument", Effect = "Allow", Action = ["ssm:SendCommand"], Resource = ["arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ec2:us-west-2:111122223333:instance/i-0fedcba9876543210", "arn:aws:ssm:us-west-2::document/AWS-RunShellScript"] }),
      jsonencode({ Sid = "FollowStart", Effect = "Allow", Action = ["ssm:GetCommandInvocation", "ssm:DescribeInstanceInformation"], Resource = "*" }),
      jsonencode({ Sid = "OwnStateOnly", Effect = "Allow", Action = ["ssm:GetParameter", "ssm:PutParameter"], Resource = ["arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/worlds/survival/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/worlds/creative/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/worlds/adventure/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/mods", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/allowlist", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/operators"] }),
      jsonencode({ Sid = "ListWorldArchivesAndCheckReadings", Effect = "Allow", Action = ["s3:ListBucket"], Resource = ["arn:aws:s3:::minecraft-test-example-backups"], Condition = { StringLike = { "s3:prefix" = ["instances/survival/crafty/*", "instances/creative/crafty/*", "instances/adventure/crafty/*", "instances/survival/readings/confirmed/", "instances/creative/readings/confirmed/", "instances/adventure/readings/confirmed/", "instances/survival/readings/????????T??????Z.json", "instances/creative/readings/????????T??????Z.json", "instances/adventure/readings/????????T??????Z.json"] } } }),
      jsonencode({ Sid = "ReadGoalReadingsOnly", Effect = "Allow", Action = ["s3:GetObject"], Resource = ["arn:aws:s3:::minecraft-test-example-backups/instances/survival/readings/????????T??????Z.json", "arn:aws:s3:::minecraft-test-example-backups/instances/creative/readings/????????T??????Z.json", "arn:aws:s3:::minecraft-test-example-backups/instances/adventure/readings/????????T??????Z.json"] }),
      jsonencode({ Sid = "ReleaseKeptArchivesOnly", Effect = "Allow", Action = ["s3:DeleteObject"], Resource = ["arn:aws:s3:::minecraft-test-example-backups/instances/survival/crafty/keep/*", "arn:aws:s3:::minecraft-test-example-backups/instances/creative/crafty/keep/*", "arn:aws:s3:::minecraft-test-example-backups/instances/adventure/crafty/keep/*"] }),
      jsonencode({ Sid = "ReadOnlyCloudflareToken", Effect = "Allow", Action = ["ssm:GetParameter"], Resource = ["arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/cloudflare-token"] }),
      jsonencode({ Sid = "DecryptTokenThroughSsmOnly", Effect = "Allow", Action = ["kms:Decrypt"], Resource = ["arn:aws:kms:us-west-2:111122223333:key/*"], Condition = { StringEquals = { "kms:ViaService" = "ssm.us-west-2.amazonaws.com" }, "ForAnyValue:StringEquals" = { "kms:ResourceAliases" = "alias/aws/ssm" } } }),
      jsonencode({ Sid = "FollowUpInItself", Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = ["arn:aws:lambda:us-west-2:111122223333:function:minecraft-test-dev-launcher"] }),
      jsonencode({ Sid = "OwnLogsOnly", Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = ["arn:aws:logs:us-west-2:111122223333:log-group:/aws/lambda/minecraft-test-dev-launcher:*"] }),
    ])
    error_message = "The launcher may start and stop only the world hosts and drive only their games, list their archives, delete only their kept archives, check and read only their goal readings, and reach only its own records, token and logs."
  }

  assert {
    condition     = { for name, value in aws_lambda_function.launcher["dev"].environment[0].variables : name => value if name != "WORLDS" } == { MODS_PARAMETER = "/minecraft-test/launcher/mods", ALLOWLIST_PARAMETER = "/minecraft-test/launcher/allowlist", OPERATORS_PARAMETER = "/minecraft-test/launcher/operators", BACKUP_BUCKET = "minecraft-test-example-backups", BEDROCK_PORT = "19132", CLOUDFLARE_ZONE_ID = "0123456789abcdef0123456789abcdef", CLOUDFLARE_TOKEN_PARAMETER = "/minecraft-test/launcher/cloudflare-token", SITE_ROLE_ARNS = "arn:aws:iam::111122223333:role/site-dev-server" }
    error_message = "The function must name the mods and allowlist records and the token only by parameter."
  }

  assert {
    condition = jsondecode(aws_lambda_function.launcher["dev"].environment[0].variables["WORLDS"]) == {
      adventure = { host_id = "i-0fedcba9876543210", hostname = "adventure.mc.example.com", launcher_state_parameter = "/minecraft-test/launcher/worlds/adventure/state", idle_stop_state_parameter = "" }
      creative  = { host_id = "i-0fedcba9876543210", hostname = "creative.mc.example.com", launcher_state_parameter = "/minecraft-test/launcher/worlds/creative/state", idle_stop_state_parameter = "" }
      survival  = { host_id = "i-0fedcba9876543210", hostname = "survival.mc.example.com", launcher_state_parameter = "/minecraft-test/launcher/worlds/survival/state", idle_stop_state_parameter = "" }
    }
    error_message = "WORLDS must give each world's host, its own address and its own start record, and no idle-stop record while the idle stop is not deployed."
  }

  assert {
    condition     = { for id, parameter in aws_ssm_parameter.world_launcher_state : id => "${parameter.type} ${parameter.name} ${parameter.value}" } == { adventure = "String /minecraft-test/launcher/worlds/adventure/state {}", creative = "String /minecraft-test/launcher/worlds/creative/state {}", survival = "String /minecraft-test/launcher/worlds/survival/state {}" } && aws_ssm_parameter.launcher_mods[0].type == "String" && aws_ssm_parameter.launcher_mods[0].value == "{}" && aws_ssm_parameter.launcher_allowlist[0].type == "String" && aws_ssm_parameter.launcher_allowlist[0].value == "[]" && aws_ssm_parameter.launcher_operators[0].name == "/minecraft-test/launcher/operators" && aws_ssm_parameter.launcher_operators[0].type == "String" && aws_ssm_parameter.launcher_operators[0].value == "{}"
    error_message = "Each world must have a plain start record of its own, beside one record of switched mods, one family allowlist and one record of operators, all empty at first."
  }

  assert {
    condition     = aws_lambda_function.launcher["dev"].architectures == tolist(["arm64"]) && aws_lambda_function.launcher["dev"].runtime == "provided.al2023" && aws_lambda_function.launcher["dev"].timeout == 900 && aws_lambda_function_event_invoke_config.launcher["dev"].maximum_retry_attempts == 0
    error_message = "The function must run the Go ARM64 bootstrap with room for a start's follow-up, which is never retried."
  }

  assert {
    condition     = aws_lambda_function_url.launcher["dev"].authorization_type == "AWS_IAM" && aws_lambda_permission.launcher_url["dev"].principal == "arn:aws:iam::111122223333:role/site-dev-server" && aws_lambda_permission.launcher_url["dev"].function_url_auth_type == "AWS_IAM" && aws_lambda_permission.launcher_invoke["dev"].principal == "arn:aws:iam::111122223333:role/site-dev-server" && aws_lambda_permission.launcher_invoke["dev"].invoked_via_function_url == true && length(aws_lambda_permission.launcher_control_url) == 0 && length(aws_lambda_permission.launcher_control_invoke) == 0
    error_message = "Only the site's role may call the launcher, and only through its signed Function URL, until a control role is configured."
  }

  assert {
    condition     = aws_cloudwatch_log_group.launcher["dev"].retention_in_days == 30 && toset([for query in aws_cloudwatch_metric_alarm.launcher_failing["dev"].metric_query : "${query.metric[0].namespace}/${query.metric[0].metric_name}/${query.metric[0].dimensions["FunctionName"]}" if length(query.metric) > 0]) == toset(["AWS/Lambda/Errors/minecraft-test-dev-launcher", "AWS/Lambda/AsyncEventsDropped/minecraft-test-dev-launcher", "Minecraft/Launcher/StartFailures/minecraft-test-dev-launcher", "Minecraft/Launcher/StopFailures/minecraft-test-dev-launcher"]) && aws_sns_topic_subscription.launcher_alerts["dev"].endpoint == "operator@example.invalid"
    error_message = "Logs must expire after 30 days, and a failed start or stop must email the private budget recipient."
  }
}

run "launcher_sees_the_idle_stop_drain" {
  command = plan

  variables {
    launcher  = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server" }, cloudflare_token_parameter = "/minecraft-test/cloudflare/token", server_name = "Our server", permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
    idle_stop = { package_path = "tests/fixtures/idle-stop.placeholder" }
  }

  override_resource {
    target = aws_instance.world
    values = { id = "i-0fedcba9876543210" }
  }

  assert {
    condition = jsondecode(aws_lambda_function.launcher["dev"].environment[0].variables["WORLDS"]) == {
      adventure = { host_id = "i-0fedcba9876543210", hostname = "adventure.mc.example.com", launcher_state_parameter = "/minecraft-test/launcher/worlds/adventure/state", idle_stop_state_parameter = "/minecraft-test/idle-stop/worlds/adventure/state" }
      creative  = { host_id = "i-0fedcba9876543210", hostname = "creative.mc.example.com", launcher_state_parameter = "/minecraft-test/launcher/worlds/creative/state", idle_stop_state_parameter = "/minecraft-test/idle-stop/worlds/creative/state" }
      survival  = { host_id = "i-0fedcba9876543210", hostname = "survival.mc.example.com", launcher_state_parameter = "/minecraft-test/launcher/worlds/survival/state", idle_stop_state_parameter = "/minecraft-test/idle-stop/worlds/survival/state" }
    }
    error_message = "With both functions deployed, WORLDS must name both of each world's records."
  }

  assert {
    condition     = aws_lambda_function.idle_stop[0].environment[0].variables["WORLDS"] == aws_lambda_function.launcher["dev"].environment[0].variables["WORLDS"]
    error_message = "The launcher and the idle stop must read the same WORLDS."
  }

  assert {
    condition     = aws_lambda_function.launcher["dev"].environment[0].variables["IDLE_MINUTES"] == "30" && aws_lambda_function.idle_stop[0].environment[0].variables["IDLE_MINUTES"] == "30"
    error_message = "The launcher and idle stop must both default to 30 minutes."
  }

  assert {
    condition     = aws_lambda_function.launcher["dev"].environment[0].variables["CLOUDFLARE_TOKEN_PARAMETER"] == "/minecraft-test/cloudflare/token" && !contains(keys(aws_lambda_function.launcher["dev"].environment[0].variables), "SERVER_NAME")
    error_message = "The launcher must read the configured token parameter; a server_name left in older private inputs is ignored."
  }

  assert {
    condition     = aws_lambda_function.launcher["dev"].function_name == "minecraft-test-dev-launcher" && aws_iam_role.launcher["dev"].name == "minecraft-test-dev-launcher" && aws_cloudwatch_log_group.launcher["dev"].name == "/aws/lambda/minecraft-test-dev-launcher"
    error_message = "The name must stay inside the resource prefix and carry the site environment the site's boundary lets it call."
  }

  assert {
    condition     = one([for statement in jsondecode(aws_iam_role_policy.launcher["dev"].policy).Statement : statement if statement.Sid == "ReadIdleStopProgress"]) == { Sid = "ReadIdleStopProgress", Effect = "Allow", Action = ["ssm:GetParameter"], Resource = ["arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/idle-stop/worlds/survival/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/idle-stop/worlds/creative/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/idle-stop/worlds/adventure/state"] }
    error_message = "The launcher may only read each world's idle-stop state, never write it."
  }

  assert {
    condition     = one([for statement in jsondecode(aws_iam_role_policy.idle_stop[0].policy).Statement : statement if statement.Sid == "ReadLauncherProgress"]) == { Sid = "ReadLauncherProgress", Effect = "Allow", Action = ["ssm:GetParameter"], Resource = ["arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/worlds/survival/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/worlds/creative/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/worlds/adventure/state"] }
    error_message = "The idle stop may only read each world's launcher state, never write it, so it stands aside while the launcher stops a host."
  }

  assert {
    condition     = aws_lambda_function.idle_stop[0].environment[0].variables["CLOUDFLARE_TOKEN_PARAMETER"] == "/minecraft-test/cloudflare/token" && one([for statement in jsondecode(aws_iam_role_policy.idle_stop[0].policy).Statement : statement.Resource if statement.Sid == "ReadOnlyCloudflareToken"]) == ["arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/cloudflare/token"]
    error_message = "The idle stop must read the same Cloudflare token SecureString as the launcher, so there is one copy of the token."
  }

  assert {
    condition     = aws_iam_role.idle_stop[0].permissions_boundary == "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary"
    error_message = "Without a boundary of its own, the idle-stop role takes the launcher's, which the operator may create roles under."
  }
}

run "launcher_receives_configured_idle_minutes" {
  command = plan

  variables {
    launcher  = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
    idle_stop = { package_path = "tests/fixtures/idle-stop.placeholder", idle_minutes = 45 }
  }

  override_resource {
    target = aws_instance.world
    values = { id = "i-0fedcba9876543210" }
  }

  assert {
    condition     = aws_lambda_function.launcher["dev"].environment[0].variables["IDLE_MINUTES"] == "45" && aws_lambda_function.idle_stop[0].environment[0].variables["IDLE_MINUTES"] == "45"
    error_message = "The launcher and idle stop must both receive the configured idle_minutes."
  }
}

run "launcher_admits_the_control_role_on_every_site" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server", prod = "arn:aws:iam::111122223333:role/site-prod-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary", control_role_arn = "arn:aws:iam::111122223333:role/minecraft-server-control" }
  }
  assert {
    condition     = keys(aws_lambda_permission.launcher_control_url) == ["dev", "prod"] && aws_lambda_permission.launcher_control_url["dev"].principal == "arn:aws:iam::111122223333:role/minecraft-server-control" && aws_lambda_permission.launcher_control_url["prod"].function_url_auth_type == "AWS_IAM" && aws_lambda_permission.launcher_control_invoke["prod"].principal == "arn:aws:iam::111122223333:role/minecraft-server-control" && aws_lambda_permission.launcher_control_invoke["dev"].invoked_via_function_url == true
    error_message = "The control role may call each site's function, only through its signed Function URL, beside that site's own role."
  }
  assert {
    condition     = aws_lambda_permission.launcher_url["dev"].principal == "arn:aws:iam::111122223333:role/site-dev-server" && aws_lambda_permission.launcher_url["prod"].principal == "arn:aws:iam::111122223333:role/site-prod-server"
    error_message = "The sites' own permissions must stay as they are beside the control role's."
  }
  assert {
    condition     = aws_lambda_function.launcher["dev"].environment[0].variables["SITE_ROLE_ARNS"] == "arn:aws:iam::111122223333:role/site-dev-server,arn:aws:iam::111122223333:role/site-prod-server" && aws_lambda_function.launcher["prod"].environment[0].variables["SITE_ROLE_ARNS"] == aws_lambda_function.launcher["dev"].environment[0].variables["SITE_ROLE_ARNS"]
    error_message = "Every function must know every site's role, so it refuses them a forced stop and the allowlist."
  }
}

run "reject_a_control_role_in_another_account" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary", control_role_arn = "arn:aws:iam::999900001111:role/minecraft-server-control" }
  }
  expect_failures = [var.launcher]
}

run "ci_deploys_as_the_operator_without_assuming_it" {
  command = plan
  variables {
    operator_role_arn = null
    package_dir       = "tests/fixtures/packages"
    launcher          = { sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
    idle_stop         = {}
  }
  assert {
    condition     = output.deployment.operator_role_arn == null && aws_lambda_function.launcher["dev"].filename == "tests/fixtures/packages/launcher.zip" && aws_lambda_function.idle_stop[0].filename == "tests/fixtures/packages/idle-stop.zip"
    error_message = "The Deploy workflow runs as the operator role itself and reads both packages from package_dir; the private inputs name no package paths."
  }
}

run "reject_a_function_without_a_package_anywhere" {
  command = plan
  variables {
    launcher = { sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
  }
  expect_failures = [var.launcher]
}

run "reject_a_package_dir_with_a_trailing_slash" {
  command = plan
  variables {
    package_dir = "tests/fixtures/packages/"
  }
  expect_failures = [var.package_dir]
}

run "launcher_serves_every_site_from_the_same_start_records" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server", prod = "arn:aws:iam::111122223333:role/site-prod-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
  }
  assert {
    condition     = keys(aws_lambda_function.launcher) == ["dev", "prod"] && aws_lambda_function.launcher["dev"].function_name == "minecraft-test-dev-launcher" && aws_lambda_function.launcher["prod"].function_name == "minecraft-test-prod-launcher" && aws_iam_role.launcher["prod"].name == "minecraft-test-prod-launcher" && aws_cloudwatch_log_group.launcher["prod"].name == "/aws/lambda/minecraft-test-prod-launcher" && aws_sns_topic.launcher_alerts["prod"].name == "minecraft-test-prod-launcher-alerts" && aws_cloudwatch_metric_alarm.launcher_failing["prod"].alarm_name == "minecraft-test-prod-launcher-failing"
    error_message = "Each Lobby environment must get its own function, role, logs, topic and alarm, named <prefix>-<environment>-launcher so that environment's site boundary allows the call."
  }
  assert {
    condition     = aws_lambda_permission.launcher_url["dev"].principal == "arn:aws:iam::111122223333:role/site-dev-server" && aws_lambda_permission.launcher_invoke["dev"].principal == "arn:aws:iam::111122223333:role/site-dev-server" && aws_lambda_permission.launcher_url["prod"].principal == "arn:aws:iam::111122223333:role/site-prod-server" && aws_lambda_permission.launcher_invoke["prod"].principal == "arn:aws:iam::111122223333:role/site-prod-server" && aws_lambda_function_url.launcher["prod"].authorization_type == "AWS_IAM"
    error_message = "Each environment's function may be called only by that environment's site role, through its signed Function URL."
  }
  assert {
    condition     = length(aws_ssm_parameter.world_launcher_state) == 3 && length(aws_ssm_parameter.launcher_mods) == 1 && length(aws_ssm_parameter.launcher_allowlist) == 1 && length(aws_ssm_parameter.launcher_operators) == 1 && aws_lambda_function.launcher["dev"].environment[0].variables == aws_lambda_function.launcher["prod"].environment[0].variables
    error_message = "Every environment's function must start the same world hosts from the same start records and token, so a start from one site shows on the others."
  }
  assert {
    condition     = one([for statement in jsondecode(aws_iam_role_policy.launcher["prod"].policy).Statement : statement if statement.Sid == "FollowUpInItself"]).Resource == ["arn:aws:lambda:us-west-2:111122223333:function:minecraft-test-prod-launcher"] && one([for statement in jsondecode(aws_iam_role_policy.launcher["prod"].policy).Statement : statement if statement.Sid == "OwnLogsOnly"]).Resource == ["arn:aws:logs:us-west-2:111122223333:log-group:/aws/lambda/minecraft-test-prod-launcher:*"] && one([for statement in jsondecode(aws_iam_role_policy.launcher["prod"].policy).Statement : statement if statement.Sid == "OwnStateOnly"]).Resource == ["arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/worlds/survival/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/worlds/creative/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/worlds/adventure/state", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/mods", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/allowlist", "arn:aws:ssm:us-west-2:111122223333:parameter/minecraft-test/launcher/operators"]
    error_message = "A function may finish starts only in itself and write only its own logs, while sharing the worlds' start records."
  }
  assert {
    condition     = toset([for query in aws_cloudwatch_metric_alarm.launcher_failing["prod"].metric_query : query.metric[0].dimensions["FunctionName"] if length(query.metric) > 0]) == toset(["minecraft-test-prod-launcher"])
    error_message = "Each environment's alarm must watch its own function."
  }
  assert {
    condition     = keys(output.launchers) == ["dev", "prod"] && output.launchers["prod"].function_arn == "arn:aws:lambda:us-west-2:111122223333:function:minecraft-test-prod-launcher" && output.launchers["dev"].function_arn == "arn:aws:lambda:us-west-2:111122223333:function:minecraft-test-dev-launcher"
    error_message = "The launchers output must give each site's deployment the function ARN it allows the site role to invoke."
  }
}

run "reject_launcher_without_sites" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = {}, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
  }
  expect_failures = [var.launcher]
}

run "reject_launcher_without_a_site_role" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "*" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
  }
  expect_failures = [var.launcher]
}

run "reject_launcher_token_outside_its_prefix" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server" }, cloudflare_token_parameter = "/portfolio/lambda/prod/token", permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
  }
  expect_failures = [var.launcher]
}

run "reject_launcher_site_key_that_is_not_an_environment_name" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { "dev-*" = "arn:aws:iam::111122223333:role/site-dev-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
  }
  expect_failures = [var.launcher]
}

run "reject_launcher_without_its_boundary" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server" }, permissions_boundary_arn = null }
  }
  expect_failures = [var.launcher]
}

run "reject_launcher_boundary_inside_the_resource_prefix" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::111122223333:role/site-dev-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-test-launcher-boundary" }
  }
  expect_failures = [var.launcher]
}

run "reject_launcher_site_role_in_another_account" {
  command = plan
  variables {
    launcher = { package_path = "tests/fixtures/idle-stop.placeholder", sites = { dev = "arn:aws:iam::999900001111:role/site-dev-server" }, permissions_boundary_arn = "arn:aws:iam::111122223333:policy/minecraft-launcher-boundary" }
  }
  expect_failures = [var.launcher]
}
