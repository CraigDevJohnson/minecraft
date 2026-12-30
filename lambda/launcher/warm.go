package main

import (
	"context"
	"errors"
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	"github.com/aws/aws-sdk-go-v2/service/ssm"
	"github.com/aws/smithy-go"
)

const warmTimeout = time.Second

// Warm reads this world's host and record once each, so the first request finds the credentials resolved and a
// connection open to EC2 and to SSM.
func (l *Launcher) Warm(ctx context.Context) {
	ctx, cancel := context.WithTimeout(ctx, warmTimeout)
	defer cancel()
	var reads sync.WaitGroup
	reads.Go(func() {
		_, err := l.EC2.DescribeInstances(ctx, &ec2.DescribeInstancesInput{InstanceIds: []string{l.Config.HostID}},
			func(o *ec2.Options) { o.Retryer = aws.NopRetryer{} })
		l.logWarm("ec2", err)
	})
	reads.Go(func() {
		_, err := l.SSM.GetParameter(ctx, &ssm.GetParameterInput{Name: aws.String(l.Config.StateParameter)},
			func(o *ssm.Options) { o.Retryer = aws.NopRetryer{} })
		l.logWarm("ssm", err)
	})
	reads.Wait()
}

func (l *Launcher) logWarm(service string, err error) {
	if err == nil {
		return
	}
	// AWS names its account and roles in a refusal's message, so only the refusal's code is logged.
	var refused smithy.APIError
	code := ""
	if errors.As(err, &refused) {
		code = refused.ErrorCode()
	}
	l.Log.Warn("warm-up", "service", service, "aws_code", code, "timed_out", errors.Is(err, context.DeadlineExceeded))
}
