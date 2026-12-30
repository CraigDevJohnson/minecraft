locals {
  # One function per Lobby environment the launcher serves (var.launcher.sites), all starting the same world hosts.
  launcher_sites    = var.launcher == null ? {} : var.launcher.sites
  launcher_count    = var.launcher == null ? 0 : 1
  goal_reading_keys = [for id in local.world_ids : "instances/${id}/readings/????????T??????Z.json"]
  # The operator's control role (the Server control workflow and the Task targets) may call every site's
  # function; without one, only the sites may.
  launcher_control_sites = try(var.launcher.control_role_arn, null) == null ? {} : local.launcher_sites
  launcher_package_path  = var.package_dir == null ? try(var.launcher.package_path, null) : "${var.package_dir}/launcher.zip"
  # The site may call only backends named *-<its environment>-* (the-lobby's site boundary), so each name carries the environment it serves.
  launcher_names = { for environment in keys(local.launcher_sites) : environment => "${var.resource_prefix}-${environment}-launcher" }
  launcher_arns  = { for environment, name in local.launcher_names : environment => "arn:aws:lambda:${var.region}:${var.account_id}:function:${name}" }
  # The Cloudflare token belongs to the deployment, not to a site, so every function shares it.
  launcher_token_name      = try(coalesce(var.launcher.cloudflare_token_parameter, "/${var.resource_prefix}/launcher/cloudflare-token"), null)
  launcher_token_arn       = "${local.parameter_arn_base}${coalesce(local.launcher_token_name, "/absent")}"
  launcher_log_group_names = { for environment, name in local.launcher_names : environment => "/aws/lambda/${name}" }
}

# The deployment that existed before launchers were per environment served dev as instance [0]. These move
# it in place of replacing it; delete them once every deployment has applied this version.
moved {
  from = aws_iam_role.launcher[0]
  to   = aws_iam_role.launcher["dev"]
}

moved {
  from = aws_iam_role_policy.launcher[0]
  to   = aws_iam_role_policy.launcher["dev"]
}

moved {
  from = aws_cloudwatch_log_group.launcher[0]
  to   = aws_cloudwatch_log_group.launcher["dev"]
}

moved {
  from = aws_lambda_function.launcher[0]
  to   = aws_lambda_function.launcher["dev"]
}

moved {
  from = aws_lambda_function_event_invoke_config.launcher[0]
  to   = aws_lambda_function_event_invoke_config.launcher["dev"]
}

moved {
  from = aws_lambda_function_url.launcher[0]
  to   = aws_lambda_function_url.launcher["dev"]
}

moved {
  from = aws_lambda_permission.launcher_url[0]
  to   = aws_lambda_permission.launcher_url["dev"]
}

moved {
  from = aws_lambda_permission.launcher_invoke[0]
  to   = aws_lambda_permission.launcher_invoke["dev"]
}

moved {
  from = aws_sns_topic.launcher_alerts[0]
  to   = aws_sns_topic.launcher_alerts["dev"]
}

moved {
  from = aws_sns_topic_subscription.launcher_alerts[0]
  to   = aws_sns_topic_subscription.launcher_alerts["dev"]
}

moved {
  from = aws_cloudwatch_metric_alarm.launcher_failing[0]
  to   = aws_cloudwatch_metric_alarm.launcher_failing["dev"]
}

resource "aws_iam_role" "launcher" {
  for_each = local.launcher_sites
  name     = local.launcher_names[each.key]
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
  permissions_boundary = var.launcher.permissions_boundary_arn
  tags                 = { Purpose = "launcher-credentials" }
}

resource "aws_iam_role_policy" "launcher" {
  for_each = local.launcher_sites
  name     = "launcher"
  role     = aws_iam_role.launcher[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "ObserveHost"
        Effect   = "Allow"
        Action   = ["ec2:DescribeInstances"]
        Resource = "*"
      },
      {
        Sid      = "StartOnlyWorldHosts"
        Effect   = "Allow"
        Action   = ["ec2:StartInstances"]
        Resource = local.world_host_arns
      },
      {
        # A stop goes through the host's drain first (ADR 0006); EC2 stops only after its evidence is complete.
        Sid      = "StopOnlyWorldHosts"
        Effect   = "Allow"
        Action   = ["ec2:StopInstances"]
        Resource = local.world_host_arns
      },
      {
        Sid      = "StartGameOnlyOnWorldHostsWithShellDocument"
        Effect   = "Allow"
        Action   = ["ssm:SendCommand"]
        Resource = concat(local.world_host_arns, ["arn:aws:ssm:${var.region}::document/AWS-RunShellScript"])
      },
      {
        Sid      = "FollowStart"
        Effect   = "Allow"
        Action   = ["ssm:GetCommandInvocation", "ssm:DescribeInstanceInformation"]
        Resource = "*"
      },
      {
        # Each world's start record, and the three records every world shares: the mods Members switched, the
        # family allowlist and each world's operators.
        Sid      = "OwnStateOnly"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:PutParameter"]
        Resource = concat([for id in local.world_ids : "${local.parameter_arn_base}${aws_ssm_parameter.world_launcher_state[id].name}"], ["${local.parameter_arn_base}${aws_ssm_parameter.launcher_mods[0].name}", "${local.parameter_arn_base}${aws_ssm_parameter.launcher_allowlist[0].name}", "${local.parameter_arn_base}${aws_ssm_parameter.launcher_operators[0].name}"])
      },
      {
        Sid      = "ListWorldArchivesAndCheckReadings"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = [local.backup_bucket_arn]
        Condition = {
          StringLike = { "s3:prefix" = concat(
            [for id in local.world_ids : "instances/${id}/crafty/*"],
            [for id in local.world_ids : "instances/${id}/readings/confirmed/"],
            local.goal_reading_keys,
          ) }
        }
      },
      {
        Sid      = "ReadGoalReadingsOnly"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = [for key in local.goal_reading_keys : "${local.backup_bucket_arn}/${key}"]
      },
      {
        # Without s3:DeleteObjectVersion a release only adds a delete marker, so it can be undone for 14 days (ADR 0011).
        Sid      = "ReleaseKeptArchivesOnly"
        Effect   = "Allow"
        Action   = ["s3:DeleteObject"]
        Resource = [for id in local.world_ids : "${local.backup_bucket_arn}/instances/${id}/crafty/keep/*"]
      },
      {
        Sid      = "ReadOnlyCloudflareToken"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [local.launcher_token_arn]
      },
      {
        # SecureStrings use the AWS managed aws/ssm key; decrypt only that key, only through SSM.
        Sid      = "DecryptTokenThroughSsmOnly"
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = ["arn:aws:kms:${var.region}:${var.account_id}:key/*"]
        Condition = {
          StringEquals               = { "kms:ViaService" = "ssm.${var.region}.amazonaws.com" }
          "ForAnyValue:StringEquals" = { "kms:ResourceAliases" = "alias/aws/ssm" }
        }
      },
      {
        Sid      = "FollowUpInItself"
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = [local.launcher_arns[each.key]]
      },
      {
        Sid      = "OwnLogsOnly"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["arn:aws:logs:${var.region}:${var.account_id}:log-group:${local.launcher_log_group_names[each.key]}:*"]
      },
      ], var.idle_stop == null ? [] : [{
        Sid      = "ReadIdleStopProgress"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [for id in local.world_ids : "${local.parameter_arn_base}${aws_ssm_parameter.world_idle_stop_state[id].name}"]
    }])
  })
}

resource "aws_cloudwatch_log_group" "launcher" {
  for_each          = local.launcher_sites
  name              = local.launcher_log_group_names[each.key]
  retention_in_days = 30
}

resource "aws_lambda_function" "launcher" {
  for_each         = local.launcher_sites
  function_name    = local.launcher_names[each.key]
  description      = "Answers The Lobby's Minecraft Launcher (${each.key} site) and starts or stops the family's worlds."
  role             = aws_iam_role.launcher[each.key].arn
  runtime          = "provided.al2023"
  architectures    = ["arm64"]
  handler          = "bootstrap"
  filename         = local.launcher_package_path
  source_code_hash = filebase64sha256(local.launcher_package_path)
  # Lambda gives a function processor time in step with its memory. At 128 MB the first answer after a quiet
  # spell took about 1.8 seconds, most of it starting the function and its first calls to AWS.
  memory_size = 256
  # A request answers in seconds; the follow-up run of a start or stop waits for EC2, SSM and the game, and a
  # stop's hands the rest to a fresh run when this runs out.
  timeout = 900
  environment {
    variables = merge({
      WORLDS                     = local.worlds
      MODS_PARAMETER             = aws_ssm_parameter.launcher_mods[0].name
      ALLOWLIST_PARAMETER        = aws_ssm_parameter.launcher_allowlist[0].name
      OPERATORS_PARAMETER        = aws_ssm_parameter.launcher_operators[0].name
      BACKUP_BUCKET              = var.backup_bucket_name
      BEDROCK_PORT               = "19132"
      CLOUDFLARE_ZONE_ID         = var.cloudflare_zone_id
      CLOUDFLARE_TOKEN_PARAMETER = local.launcher_token_name
      # The sites' roles may do everything but force a stop, which the launcher keeps for the operator.
      SITE_ROLE_ARNS = join(",", sort(values(local.launcher_sites)))
    }, var.idle_stop == null ? {} : { IDLE_MINUTES = tostring(var.idle_stop.idle_minutes) })
  }
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.launcher[each.key].name
  }
  depends_on = [aws_iam_role_policy.launcher]
}

# A lost follow-up is reported failed after its deadline and can be requested again, so it is never retried
# late into a session somebody else has already handled.
resource "aws_lambda_function_event_invoke_config" "launcher" {
  for_each                     = local.launcher_sites
  function_name                = aws_lambda_function.launcher[each.key].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 300
}

resource "aws_lambda_function_url" "launcher" {
  for_each           = local.launcher_sites
  function_name      = aws_lambda_function.launcher[each.key].function_name
  authorization_type = "AWS_IAM"
}

# Only this environment's site role may call the address (the-lobby ADR 0006). The second statement is the
# lambda:InvokeFunction grant AWS also requires for a Function URL, limited to calls through the URL.
resource "aws_lambda_permission" "launcher_url" {
  for_each               = local.launcher_sites
  statement_id           = "AllowSiteThroughFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.launcher[each.key].function_name
  principal              = each.value
  function_url_auth_type = "AWS_IAM"
}

resource "aws_lambda_permission" "launcher_invoke" {
  for_each                 = local.launcher_sites
  statement_id             = "AllowSiteInvokeThroughFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.launcher[each.key].function_name
  principal                = each.value
  invoked_via_function_url = true
}

# The operator's control role may call every site's function the same way (ADR 0006): the Server control
# workflow and the Task targets send it the same signed requests the site sends.
resource "aws_lambda_permission" "launcher_control_url" {
  for_each               = local.launcher_control_sites
  statement_id           = "AllowControlRoleThroughFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.launcher[each.key].function_name
  principal              = var.launcher.control_role_arn
  function_url_auth_type = "AWS_IAM"
}

resource "aws_lambda_permission" "launcher_control_invoke" {
  for_each                 = local.launcher_control_sites
  statement_id             = "AllowControlRoleInvokeThroughFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.launcher[each.key].function_name
  principal                = var.launcher.control_role_arn
  invoked_via_function_url = true
}

resource "aws_sns_topic" "launcher_alerts" {
  for_each = local.launcher_sites
  name     = "${local.launcher_names[each.key]}-alerts"
}

resource "aws_sns_topic_subscription" "launcher_alerts" {
  for_each  = local.launcher_sites
  topic_arn = aws_sns_topic.launcher_alerts[each.key].arn
  protocol  = "email"
  endpoint  = var.budget_notification_email
}

# One alarm for every way a start or stop can go wrong without a Member noticing at once: a failed run
# (Lambda's errors), a follow-up that aged out before it ran (dropped async events), and a start or stop
# request that failed or could not hand off its follow-up, which the function counts itself because the
# caller still gets an answer.
resource "aws_cloudwatch_metric_alarm" "launcher_failing" {
  for_each            = local.launcher_sites
  alarm_name          = "${local.launcher_names[each.key]}-failing"
  alarm_description   = "A start or stop through the launcher failed, lost its follow-up, or could not update DNS. See docs/operations/launcher.md."
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.launcher_alerts[each.key].arn]
  ok_actions          = [aws_sns_topic.launcher_alerts[each.key].arn]

  metric_query {
    id          = "failures"
    expression  = "FILL(errors, 0) + FILL(dropped, 0) + FILL(starts, 0) + FILL(stops, 0)"
    label       = "Launcher failures"
    return_data = true
  }
  metric_query {
    id = "errors"
    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Errors"
      dimensions  = { FunctionName = aws_lambda_function.launcher[each.key].function_name }
      period      = 300
      stat        = "Sum"
    }
  }
  metric_query {
    id = "dropped"
    metric {
      namespace   = "AWS/Lambda"
      metric_name = "AsyncEventsDropped"
      dimensions  = { FunctionName = aws_lambda_function.launcher[each.key].function_name }
      period      = 300
      stat        = "Sum"
    }
  }
  metric_query {
    id = "starts"
    metric {
      namespace   = "Minecraft/Launcher"
      metric_name = "StartFailures"
      dimensions  = { FunctionName = aws_lambda_function.launcher[each.key].function_name }
      period      = 300
      stat        = "Sum"
    }
  }
  metric_query {
    id = "stops"
    metric {
      namespace   = "Minecraft/Launcher"
      metric_name = "StopFailures"
      dimensions  = { FunctionName = aws_lambda_function.launcher[each.key].function_name }
      period      = 300
      stat        = "Sum"
    }
  }
}
