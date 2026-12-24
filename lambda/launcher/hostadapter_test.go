package main

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"io"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"testing/fstest"
)

// fakeAdapterFiles stand in for the adapter; the real files are read from the repository below.
func fakeAdapterFiles(version string) fstest.MapFS {
	files := fstest.MapFS{}
	for _, name := range adapterFiles {
		files[name] = &fstest.MapFile{Data: []byte("# " + name + " " + version + "\n")}
	}
	files["server.json"].Data = []byte(`{"version":"` + version + `"}`)
	return files
}

func loadAdapter(t *testing.T, fsys fstest.MapFS) *HostAdapter {
	t.Helper()
	adapter, err := LoadHostAdapter(fsys)
	if err != nil {
		t.Fatal(err)
	}
	return adapter
}

// runOnHost runs the adapter's installation the way SSM does, with sh, against directory, and answers its
// standard output.
func runOnHost(t *testing.T, adapter *HostAdapter, directory string) (string, error) {
	t.Helper()
	for _, tool := range []string{"sh", "base64", "gzip", "sha256sum", "mktemp", "stat", "dirname"} {
		if _, err := exec.LookPath(tool); err != nil {
			t.Skipf("%s is not installed", tool)
		}
	}
	// The host runs GNU coreutils (Ubuntu); stat -c and mv -T have no BSD equivalent.
	if exec.Command("stat", "-c", "%u", "/").Run() != nil || exec.Command("mv", "--version").Run() != nil {
		t.Skip("GNU coreutils are not installed")
	}
	// The temporary folder may be reached through a link, as /var is on macOS, and the check of the folders above
	// the adapter refuses links, so name the folder by its real path.
	if parent, err := filepath.EvalSymlinks(filepath.Dir(directory)); err == nil {
		directory = filepath.Join(parent, filepath.Base(directory))
	}
	command := exec.Command("sh", "-c", "set -eu\n"+adapter.script(directory, strconv.Itoa(os.Getuid())))
	var stdout, stderr bytes.Buffer
	command.Stdout, command.Stderr = &stdout, &stderr
	err := command.Run()
	if err != nil {
		t.Logf("stderr: %s", stderr.String())
	}
	return stdout.String(), err
}

func inode(t *testing.T, path string) uint64 {
	t.Helper()
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	return info.Sys().(*syscall.Stat_t).Ino
}

func TestTheRepositoryAdapterLoadsAndFitsOneCommand(t *testing.T) {
	adapter, err := LoadHostAdapter(checkout{os.DirFS(filepath.Join("..", ".."))})
	if err != nil {
		t.Fatal(err)
	}
	script := adapter.Script()
	for i, name := range adapterFiles {
		path := filepath.Join("..", "..", "scripts", name)
		if name == "server.json" {
			path = filepath.Join("..", "..", "runtime", "crafty", name)
		}
		content, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		unpacked, err := gzip.NewReader(base64.NewDecoder(base64.StdEncoding, strings.NewReader(adapter.encoded[i])))
		if err != nil {
			t.Fatal(err)
		}
		carried, err := io.ReadAll(unpacked)
		if err != nil {
			t.Fatal(err)
		}
		sum := sha256.Sum256(carried)
		if !strings.Contains(script, "'"+hex.EncodeToString(sum[:])+"  "+name+"'") {
			t.Fatalf("the script does not pin %s", name)
		}
		if name == "server.json" {
			var want, got any
			if json.Unmarshal(content, &want) != nil || json.Unmarshal(carried, &got) != nil || !reflect.DeepEqual(want, got) {
				t.Fatal("the server content must reach the host with the values it has in the checkout")
			}
			if bytes.ContainsAny(carried, "\n\t") {
				t.Fatal("the server content must travel without its indentation")
			}
		} else if !bytes.Equal(carried, content) {
			t.Fatalf("%s must reach the host as it is in the checkout", name)
		}
	}
	// SSM carries the whole script in one Run Command parameter. AWS documents no limit for it; a script of
	// 48 KiB is known to go through (issue #55), and the first start after this bound was raised proves the size
	// it had then (issue #98). A start that Run Command refuses for its size means the bound is too high.
	if len(script) > 64<<10 {
		t.Fatalf("the adapter script is %d bytes", len(script))
	}
}

// Each world has ten player slots, and a Member can switch on every mod it lists. The install shares one parameter
// with the mods, the roster and the operator file.
func TestEveryWorldStartFitsOneCommandWithTenPlayers(t *testing.T) {
	files := checkout{os.DirFS(filepath.Join("..", ".."))}
	adapter, err := LoadHostAdapter(files)
	if err != nil {
		t.Fatal(err)
	}
	manifest, err := LoadManifest(files)
	if err != nil {
		t.Fatal(err)
	}
	w := newWorlds(t)
	players := []Listed{listedSteve}
	for i := range 9 {
		suffix := strconv.Itoa(i)
		players = append(players, Listed{Edition: "java", Player: Player{
			UUID: "a1e00000-0000-4000-8000-00000000002" + suffix, Name: "BuilderTest" + suffix,
		}})
	}
	w.allowlistHolds(t, players...)
	operators, err := json.Marshal(map[string][]Listed{"creative": players[:1]})
	if err != nil {
		t.Fatal(err)
	}
	w.shared.params[operatorsName] = string(operators)
	allow, err := w.worlds.whitelist(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	ops, err := w.worlds.opsFile(context.Background(), "creative")
	if err != nil {
		t.Fatal(err)
	}
	w.creative.launcher.Adapter = adapter
	for _, world := range manifest.Worlds {
		command := w.creative.launcher.onHost(startScript(world.ID, slices.Sorted(maps.Keys(world.Mods)), allow, ops))
		if len(command) > 64<<10 {
			t.Errorf("the %s start command is %d bytes", world.Name, len(command))
		}
	}
}

func TestLoadHostAdapterNeedsEveryFile(t *testing.T) {
	files := fakeAdapterFiles("v1")
	delete(files, "minecraft_access.py")
	if _, err := LoadHostAdapter(files); err == nil {
		t.Fatal("a missing adapter file must fail the launcher's start-up")
	}
	files = fakeAdapterFiles("v1")
	files["minecraft_crafty.py"].Data = nil
	if _, err := LoadHostAdapter(files); err == nil {
		t.Fatal("an empty adapter file must fail the launcher's start-up")
	}
}

func TestAdapterInstallReplacesADifferentAdapterAndPrintsNothing(t *testing.T) {
	root := t.TempDir()
	directory := filepath.Join(root, "scripts")
	if err := os.Mkdir(directory, 0o755); err != nil {
		t.Fatal(err)
	}
	old := fakeAdapterFiles("v1")
	for name, file := range old {
		if err := os.WriteFile(filepath.Join(directory, name), file.Data, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(directory, "minecraft_other.py"), []byte("kept"), 0o644); err != nil {
		t.Fatal(err)
	}
	updated := fakeAdapterFiles("v2")
	stdout, err := runOnHost(t, loadAdapter(t, updated), directory)
	if err != nil || stdout != "" {
		t.Fatalf("stdout=%q err=%v", stdout, err)
	}
	for name, file := range updated {
		path := filepath.Join(directory, name)
		content, err := os.ReadFile(path)
		if err != nil || !bytes.Equal(content, file.Data) {
			t.Fatalf("%s holds %q (%v)", name, content, err)
		}
		if info, _ := os.Stat(path); info.Mode().Perm() != 0o644 {
			t.Fatalf("%s has mode %v", name, info.Mode().Perm())
		}
	}
	if content, _ := os.ReadFile(filepath.Join(directory, "minecraft_other.py")); string(content) != "kept" {
		t.Fatal("the install must touch only the adapter's own files")
	}
	entries, _ := os.ReadDir(root)
	if len(entries) != 1 {
		t.Fatalf("the install left %v beside the adapter", entries)
	}
}

func TestAdapterInstallLeavesAMatchingAdapterAlone(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "scripts")
	if err := os.Mkdir(directory, 0o755); err != nil {
		t.Fatal(err)
	}
	files := fakeAdapterFiles("v1")
	for name, file := range files {
		if err := os.WriteFile(filepath.Join(directory, name), file.Data, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	before := inode(t, filepath.Join(directory, "minecraft_crafty.py"))
	if stdout, err := runOnHost(t, loadAdapter(t, files), directory); err != nil || stdout != "" {
		t.Fatalf("stdout=%q err=%v", stdout, err)
	}
	if inode(t, filepath.Join(directory, "minecraft_crafty.py")) != before {
		t.Fatal("a matching adapter must not be replaced")
	}
}

func TestAdapterInstallReplacesMatchingFilesSomeoneElseCouldChange(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "scripts")
	if err := os.Mkdir(directory, 0o755); err != nil {
		t.Fatal(err)
	}
	files := fakeAdapterFiles("v1")
	for name, file := range files {
		if err := os.WriteFile(filepath.Join(directory, name), file.Data, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	// The right bytes, but group-writable, and one of them reached through a link: root must not run either.
	writable := filepath.Join(directory, "minecraft_crafty.py")
	if err := os.Chmod(writable, 0o664); err != nil {
		t.Fatal(err)
	}
	linked := filepath.Join(directory, "minecraft_access.py")
	elsewhere := filepath.Join(t.TempDir(), "minecraft_access.py")
	if err := os.Rename(linked, elsewhere); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(elsewhere, linked); err != nil {
		t.Fatal(err)
	}
	if stdout, err := runOnHost(t, loadAdapter(t, files), directory); err != nil || stdout != "" {
		t.Fatalf("stdout=%q err=%v", stdout, err)
	}
	for _, path := range []string{writable, linked} {
		info, err := os.Lstat(path)
		if err != nil || !info.Mode().IsRegular() || info.Mode().Perm() != 0o644 {
			t.Fatalf("%s was left as %v (%v)", path, info.Mode(), err)
		}
	}
}

func TestAdapterInstallRefusesAFolderSomeoneElseCouldChange(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "scripts")
	if err := os.Mkdir(directory, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(directory, 0o775); err != nil {
		t.Fatal(err)
	}
	if _, err := runOnHost(t, loadAdapter(t, fakeAdapterFiles("v1")), directory); err == nil {
		t.Fatal("a group-writable adapter folder must fail the command")
	}
	if entries, _ := os.ReadDir(directory); len(entries) != 0 {
		t.Fatalf("nothing may be installed into it: %v", entries)
	}
}

func TestAdapterInstallRefusesAFolderAboveItThatOthersCouldRenameItIn(t *testing.T) {
	modes := map[os.FileMode]bool{0o777: true, 0o775: true, 0o757: true, os.ModeSticky | 0o777: false, 0o755: false}
	// The folder above may be the adapter's parent or further up, as /opt is above /opt/minecraft-crafty/scripts.
	for _, below := range []string{"scripts", filepath.Join("opt", "scripts")} {
		for mode, refused := range modes {
			parent := t.TempDir()
			directory := filepath.Join(parent, below)
			if err := os.MkdirAll(directory, 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.Chmod(parent, mode); err != nil {
				t.Fatal(err)
			}
			_, err := runOnHost(t, loadAdapter(t, fakeAdapterFiles("v1")), directory)
			if refused != (err != nil) {
				t.Fatalf("a folder with mode %v above %s: err=%v", mode, below, err)
			}
			if entries, _ := os.ReadDir(directory); refused && len(entries) != 0 {
				t.Fatalf("nothing may be installed beneath it: %v", entries)
			}
		}
	}
	if os.Getuid() != 0 {
		return // only root can give the folder above to someone else
	}
	parent := t.TempDir()
	directory := filepath.Join(parent, "scripts")
	if err := os.Mkdir(directory, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chown(parent, 65534, 65534); err != nil {
		t.Fatal(err)
	}
	if _, err := runOnHost(t, loadAdapter(t, fakeAdapterFiles("v1")), directory); err == nil {
		t.Fatal("a folder above the adapter that someone else owns must fail the command")
	}
}

func TestAdapterInstallFailsWithoutTheCraftyInstallOrOnACorruptCopy(t *testing.T) {
	if _, err := runOnHost(t, loadAdapter(t, fakeAdapterFiles("v1")), filepath.Join(t.TempDir(), "missing")); err == nil {
		t.Fatal("a host without the Crafty adapter folder must fail the command")
	}
	directory := filepath.Join(t.TempDir(), "scripts")
	if err := os.Mkdir(directory, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(directory, "minecraft_content.py"), 0o755); err != nil {
		t.Fatal(err)
	}
	if _, err := runOnHost(t, loadAdapter(t, fakeAdapterFiles("v2")), directory); err == nil {
		t.Fatal("a directory in place of an adapter file must fail the command, not take the file inside it")
	}
	if info, err := os.Stat(filepath.Join(directory, "minecraft_content.py")); err != nil || !info.IsDir() {
		t.Fatalf("the directory must be left for an operator to look at: %v", err)
	}
	if err := os.Remove(filepath.Join(directory, "minecraft_content.py")); err != nil {
		t.Fatal(err)
	}
	for _, name := range adapterFiles {
		_ = os.Remove(filepath.Join(directory, name))
	}
	adapter := loadAdapter(t, fakeAdapterFiles("v2"))
	adapter.sums[2] = strings.Repeat("0", 64) // what arrives does not match what the launcher pinned
	if _, err := runOnHost(t, adapter, directory); err == nil {
		t.Fatal("a copy that fails its checksum must fail the command")
	}
	if entries, _ := os.ReadDir(directory); len(entries) != 0 {
		t.Fatalf("a failed install installed %v", entries)
	}
}

func TestCommandsRunAfterTheAdapterInstall(t *testing.T) {
	r := finishRig(t)
	r.launcher.Adapter = loadAdapter(t, fakeAdapterFiles("v1"))
	if err := r.launcher.FinishStart(context.Background()); err != nil {
		t.Fatal(err)
	}
	install := r.launcher.Adapter.Script()
	want := "set -eu\n" + install + "\n" + startCommand
	if len(r.ssm.commands) != 1 || r.ssm.commands[0] != want {
		t.Fatalf("commands %q", r.ssm.commands)
	}

	a := allowlistRig(t)
	a.survival.launcher.Adapter = r.launcher.Adapter
	if _, err := a.worlds.Allowlist(context.Background(), AllowlistRequest{Operation: "add", Edition: "java", Name: "Steve"}); err != nil {
		t.Fatal(err)
	}
	script := a.survival.ssm.commands[0]
	if !strings.HasPrefix(script, "set -eu\n"+install+"\n") || strings.Index(script, `player="$(mktemp)"`) < len(install) {
		t.Fatalf("the allowlist must run after the install:\n%s", script)
	}

	// The restore runs on the adapter this launcher carries, which is the one that knows how to restore.
	restore := restoreRig(t)
	restore.launcher.Adapter = r.launcher.Adapter
	if err := restore.launcher.FinishStart(context.Background()); err != nil {
		t.Fatal(err)
	}
	if want := "set -eu\n" + install + "\n" + restoreCommand; len(restore.ssm.commands) != 1 || restore.ssm.commands[0] != want {
		t.Fatalf("commands %q", restore.ssm.commands)
	}

	// The drain installs too, so a host that never got as far as a start, and so holds no adapter, can still be
	// stopped. The check that follows the drain runs the adapter the drain installed.
	stop := stopRig(t)
	stop.launcher.Adapter = r.launcher.Adapter
	if err := stop.launcher.FinishStop(context.Background()); err != nil {
		t.Fatal(err)
	}
	if want := "set -eu\n" + install + "\n" + remoteCommand + " host-drain|" + remoteCommand + " host-status"; strings.Join(stop.ssm.commands, "|") != want {
		t.Fatalf("commands %q", stop.ssm.commands)
	}
}
