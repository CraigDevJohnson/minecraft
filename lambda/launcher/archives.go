package main

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/s3"
)

const (
	maxArchives          = 50
	checksumRequiredFrom = "20261011T000000Z.tar.gz"
)

var (
	ErrArchiveNotFound     = errors.New("archive not found")
	ErrArchiveIncomplete   = errors.New("archive has no checksum")
	ErrArchivesUnconfirmed = errors.New("could not confirm the archives")
)

// ArchiveList is the answer to GET /server/archives: one world's archives in the backup bucket, regular before kept.
type ArchiveList struct {
	World    string    `json:"world"`
	Archives []Archive `json:"archives"`
}

// Archive is one archive of a world. Name is what POST /server/restore takes as its archive.
type Archive struct {
	Name     string    `json:"name"`
	Size     int64     `json:"size"`
	Modified time.Time `json:"modified"`
	Kept     bool      `json:"kept,omitempty"`
}

// The archive and its checksum can land on different pages.
type archivePair struct {
	archive  Archive
	checksum bool
}

func (p archivePair) check() error {
	if p.archive.Name == "" {
		return ErrArchiveNotFound
	}
	mayHaveMetadataChecksum := !p.archive.Kept && p.archive.Name < checksumRequiredFrom
	if !p.checksum && !mayHaveMetadataChecksum {
		return ErrArchiveIncomplete
	}
	return nil
}

func (w *Worlds) listArchives(ctx context.Context, prefix, requested string) (map[string]archivePair, error) {
	input := &s3.ListObjectsV2Input{Bucket: aws.String(w.BackupBucket), Prefix: aws.String(prefix + requested)}
	pages := s3.NewListObjectsV2Paginator(w.S3, input, func(o *s3.ListObjectsV2PaginatorOptions) {
		o.StopOnDuplicateToken = true
	})
	pairs := map[string]archivePair{}
	for pages.HasMorePages() {
		page, err := pages.NextPage(ctx)
		if err != nil {
			return nil, fmt.Errorf("%w: %w", ErrArchivesUnconfirmed, err)
		}
		if aws.ToBool(page.IsTruncated) && !pages.HasMorePages() {
			return nil, ErrArchivesUnconfirmed
		}
		for _, object := range page.Contents {
			key, ok := strings.CutPrefix(aws.ToString(object.Key), prefix)
			if !ok {
				continue
			}
			name, checksum := strings.CutSuffix(key, ".sha256")
			if !archiveName.MatchString(name) {
				continue
			}
			pair := pairs[name]
			if checksum {
				pair.checksum = true
			} else {
				pair.archive = Archive{
					Name:     name,
					Size:     aws.ToInt64(object.Size),
					Modified: aws.ToTime(object.LastModified).UTC(),
					Kept:     strings.HasPrefix(name, "keep/"),
				}
			}
			pairs[name] = pair
		}
	}
	return pairs, nil
}

// Archives lists the archives the host adapter can try to restore, regular before kept, each newest first.
func (w *Worlds) Archives(ctx context.Context, world string) (ArchiveList, error) {
	launcher, ok := w.Launchers[world]
	if !ok {
		return ArchiveList{}, ErrUnknownWorld
	}
	pairs, err := w.listArchives(ctx, launcher.restoreKey(""), "")
	if err != nil {
		return ArchiveList{}, err
	}
	archives := []Archive{}
	for _, pair := range pairs {
		if pair.check() == nil {
			archives = append(archives, pair.archive)
		}
	}
	slices.SortFunc(archives, func(a, b Archive) int {
		if a.Kept == b.Kept {
			return strings.Compare(b.Name, a.Name)
		}
		if a.Kept {
			return 1
		}
		return -1
	})
	return ArchiveList{World: world, Archives: archives[:min(len(archives), maxArchives)]}, nil
}
