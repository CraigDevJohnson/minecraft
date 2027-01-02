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
	maxOrdinaryArchives  = 50
	checksumRequiredFrom = "20261011T000000Z.tar.gz"
)

var (
	ErrArchiveNotFound     = errors.New("archive not found")
	ErrArchiveIncomplete   = errors.New("archive has no checksum")
	ErrArchivesUnconfirmed = errors.New("could not confirm the archives")
	ErrBadReleaseRequest   = errors.New("bad release request")
	ErrNoNewerArchive      = errors.New("no newer ordinary archive")
	ErrRestoreInProgress   = errors.New("the archive is being restored")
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

// Archives lists the archives the host adapter can try to restore: the newest ordinary ones up to
// maxOrdinaryArchives, then every kept one, each newest first.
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
	ordinary := 0
	for _, pair := range pairs {
		if pair.check() != nil {
			continue
		}
		archives = append(archives, pair.archive)
		if !pair.archive.Kept {
			ordinary++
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
	// Only ordinary archives are limited. A kept archive stays until someone releases it, so each one is listed.
	archives = slices.Delete(archives, min(ordinary, maxOrdinaryArchives), ordinary)
	return ArchiveList{World: world, Archives: archives}, nil
}

// Release removes one kept archive and its checksum. A retry after a partial release removes only what remains.
func (w *Worlds) Release(ctx context.Context, world, archive string) error {
	keptAt, ok := archiveStamp(archive)
	if !ok || !strings.HasPrefix(archive, "keep/") {
		return ErrBadReleaseRequest
	}
	launcher, ok := w.Launchers[world]
	if !ok {
		return ErrUnknownWorld
	}
	pairs, err := w.listArchives(ctx, launcher.restoreKey(""), "")
	if err != nil {
		return err
	}
	kept, ok := pairs[archive]
	if !ok {
		return ErrArchiveNotFound
	}
	if err := launcher.checkReleaseAfterListing(ctx, archive, keptAt, pairs); err != nil {
		return err
	}

	key := launcher.restoreKey(archive)
	var keys []string
	if kept.archive.Name != "" {
		keys = append(keys, key)
	}
	if kept.checksum {
		keys = append(keys, key+".sha256")
	}
	for _, key := range keys {
		if _, err := w.S3.DeleteObject(ctx, &s3.DeleteObjectInput{Bucket: aws.String(w.BackupBucket), Key: aws.String(key)}); err != nil {
			return fmt.Errorf("delete a kept object: %w", err)
		}
	}
	return nil
}

func (l *Launcher) checkReleaseAfterListing(ctx context.Context, archive string, cutoff time.Time, pairs map[string]archivePair) error {
	session, err := l.loadSession(ctx)
	if err != nil {
		return err
	}
	if session.Phase == Restoring && session.RestoreKey == l.restoreKey(archive) {
		return ErrRestoreInProgress
	}
	receipt, err := l.validatedReceipt(session)
	if err != nil {
		return err
	}
	if receipt != nil && receipt.Archive == archive {
		accepted, err := time.Parse(time.RFC3339Nano, receipt.AcceptedAt)
		if err != nil {
			return err
		}
		if accepted.After(cutoff) {
			cutoff = accepted
		}
	}
	for name, pair := range pairs {
		// S3 listings cannot confirm a legacy archive's metadata checksum.
		if pair.archive.Kept || !pair.checksum || pair.check() != nil {
			continue
		}
		if stamp, ok := archiveStamp(name); ok && stamp.After(cutoff) {
			return nil
		}
	}
	return ErrNoNewerArchive
}
