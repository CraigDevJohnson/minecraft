package main

import (
	"bytes"
	"context"
	"io"
	"slices"
	"strings"
	"sync"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	s3types "github.com/aws/aws-sdk-go-v2/service/s3/types"
)

// fakeS3 answers a listing of the backup bucket from pages of objects, as S3 pages a long listing, and records
// what it was asked for.
type fakeS3 struct {
	mu           sync.Mutex
	pages        [][]s3types.Object
	err          error
	errPage      int
	missingToken bool
	onList       func()
	asked        []s3.ListObjectsV2Input
	objects      map[string][]byte
	getErr       error
	got          []string

	deleteRequests []s3.DeleteObjectInput
	deleteErrs     map[string]error
}

func (f *fakeS3) DeleteObject(ctx context.Context, input *s3.DeleteObjectInput, _ ...func(*s3.Options)) (*s3.DeleteObjectOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	key := aws.ToString(input.Key)
	f.deleteRequests = append(f.deleteRequests, *input)
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if err := f.deleteErrs[key]; err != nil {
		return nil, err
	}
	for i, page := range f.pages {
		f.pages[i] = slices.DeleteFunc(slices.Clone(page), func(o s3types.Object) bool { return aws.ToString(o.Key) == key })
	}
	return &s3.DeleteObjectOutput{DeleteMarker: aws.Bool(true)}, nil
}

func (f *fakeS3) keys() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	held := []string{}
	for _, page := range f.pages {
		for _, object := range page {
			held = append(held, aws.ToString(object.Key))
		}
	}
	return held
}

func (f *fakeS3) GetObject(ctx context.Context, input *s3.GetObjectInput, _ ...func(*s3.Options)) (*s3.GetObjectOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	key := aws.ToString(input.Key)
	f.got = append(f.got, key)
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if f.getErr != nil {
		return nil, f.getErr
	}
	body, ok := f.objects[key]
	if !ok {
		return nil, &s3types.NoSuchKey{}
	}
	return &s3.GetObjectOutput{Body: io.NopCloser(bytes.NewReader(body))}, nil
}

func (f *fakeS3) ListObjectsV2(_ context.Context, input *s3.ListObjectsV2Input, _ ...func(*s3.Options)) (*s3.ListObjectsV2Output, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.asked = append(f.asked, *input)
	if f.onList != nil {
		f.onList()
	}
	page := 0
	if input.ContinuationToken != nil {
		page = len(aws.ToString(input.ContinuationToken))
	}
	if f.err != nil && page == f.errPage {
		return nil, f.err
	}
	output := &s3.ListObjectsV2Output{IsTruncated: aws.Bool(f.missingToken)}
	if key := aws.ToString(input.Prefix); strings.Contains(key, "/readings/") {
		for object := range f.objects {
			if strings.HasPrefix(object, key) {
				output.Contents = append(output.Contents, s3types.Object{Key: aws.String(object)})
			}
		}
		return output, nil
	}
	if page < len(f.pages) {
		output.Contents = f.pages[page]
	}
	if page+1 < len(f.pages) {
		// The token's length is the next page's index.
		token := make([]byte, page+1)
		for i := range token {
			token[i] = 'x'
		}
		output.IsTruncated = aws.Bool(true)
		output.NextContinuationToken = aws.String(string(token))
	}
	return output, nil
}
