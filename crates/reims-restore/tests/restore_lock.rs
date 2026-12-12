use std::fs::{self, File};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::AtomicBool;
use std::sync::mpsc;
use std::time::Duration;

use reims_restore::manifest::{DEVICE_CLASS, VARIANT_ERASE, VARIANT_INSTALL};
use reims_restore::pipeline::{self, Event, Restore};

const PART: &[u8] = b"disk bytes from the first restore";
const TIMEOUT: Duration = Duration::from_secs(15);

// Reap only the process this test started, including on assertion failure or timeout.
struct TestChild(Child);

impl Drop for TestChild {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

#[test]
#[ignore = "started as the lock holder by the cross-process test"]
fn holder() {
    let Some(dir) = std::env::var_os("REIMS_TEST_RESTORE_DIR").map(PathBuf::from) else {
        return;
    };
    let job = Restore {
        ipsw: dir.join("missing.ipsw"),
        dir,
        disk_size: pipeline::MIN_DISK,
        ecid: None,
    };
    let result = pipeline::run(
        &job,
        &mut |event| {
            if matches!(event, Event::Step(s) if s == "Reading the IPSW") {
                fs::write(job.dir.join("disk.img.part"), PART).unwrap();
                println!("\nREADY");
                io::stdout().flush().unwrap();
                io::stdin().read_exact(&mut [0]).unwrap();
            }
        },
        &AtomicBool::new(false),
    );
    panic!("holder returned before it was killed: {result:?}");
}

fn restore_error(ipsw: &Path, dir: &Path) -> String {
    let mut child = TestChild(
        Command::new(env!("CARGO_BIN_EXE_reims-restore"))
            .arg("restore")
            .arg(ipsw)
            .arg(dir)
            .args(["--disk-gib", "1"])
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );
    let stderr = child.0.stderr.take().unwrap();
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(io::read_to_string(stderr));
    });
    let log = rx.recv_timeout(TIMEOUT).expect("CLI timed out").unwrap();
    assert!(!child.0.wait().unwrap().success(), "{log}");
    log
}

fn manifest_only_ipsw(path: &Path) {
    let mut zip = zip::ZipWriter::new(File::create(path).unwrap());
    zip.start_file(
        "BuildManifest.plist",
        zip::write::SimpleFileOptions::default(),
    )
    .unwrap();
    write!(
        zip,
        "<plist version=\"1.0\"><dict>
        <key>ProductVersion</key><string>15.6.1</string>
        <key>ProductBuildVersion</key><string>24G90</string>
        <key>BuildIdentities</key><array>"
    )
    .unwrap();
    for variant in [VARIANT_INSTALL, VARIANT_ERASE] {
        write!(
            zip,
            "<dict><key>Info</key><dict>
            <key>DeviceClass</key><string>{DEVICE_CLASS}</string>
            <key>Variant</key><string>{variant}</string></dict></dict>"
        )
        .unwrap();
    }
    zip.write_all(b"</array></dict></plist>").unwrap();
    zip.finish().unwrap();
}

#[test]
fn a_link_at_the_lock_name_is_refused_before_any_events() {
    let root = std::env::temp_dir().join(format!("reims-restore-lock-{}", uuid::Uuid::new_v4()));
    let job = Restore {
        dir: root.join("vm"),
        ipsw: root.join("missing.ipsw"),
        disk_size: pipeline::MIN_DISK,
        ecid: None,
    };
    fs::create_dir_all(&job.dir).unwrap();
    let disk = job.dir.join(pipeline::DISK);
    #[cfg(unix)]
    std::os::unix::fs::symlink(&disk, job.dir.join(".reims-restore.lock")).unwrap();
    #[cfg(windows)]
    {
        fs::create_dir(root.join("target")).unwrap();
        let junction = Command::new("cmd.exe")
            .current_dir(&root)
            .args([
                "/d",
                "/c",
                "mklink",
                "/J",
                r"vm\.reims-restore.lock",
                "target",
            ])
            .output()
            .unwrap();
        assert!(junction.status.success(), "{junction:?}");
    }

    let err = pipeline::run(
        &job,
        &mut |e| panic!("unexpected event: {e:?}"),
        &AtomicBool::new(false),
    )
    .unwrap_err();
    assert!(err.to_string().contains("open restore lock"), "{err:#}");
    #[cfg(windows)]
    assert_eq!(
        err.root_cause().to_string(),
        "restore lock is a reparse point"
    );
    #[cfg(unix)]
    assert_eq!(
        err.downcast_ref::<io::Error>().unwrap().raw_os_error(),
        Some(libc::ELOOP)
    );
    assert!(!disk.try_exists().unwrap());
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn another_restore_is_excluded_until_the_holder_exits() {
    let root = std::env::temp_dir().join(format!("reims-restore-lock-{}", uuid::Uuid::new_v4()));
    let dir = root.join("vm");
    fs::create_dir_all(&dir).unwrap();
    let mut holder = TestChild(
        Command::new(std::env::current_exe().unwrap())
            .args(["--ignored", "--exact", "holder", "--nocapture"])
            .env("REIMS_TEST_RESTORE_DIR", &dir)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap(),
    );
    let stdout = holder.0.stdout.take().unwrap();
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        for line in BufReader::new(stdout).lines() {
            if line.unwrap() == "READY" {
                let _ = tx.send(());
                return;
            }
        }
    });
    rx.recv_timeout(TIMEOUT).expect("holder never became ready");

    let missing = root.join("missing.ipsw");
    let part = dir.join("disk.img.part");
    let lock = dir.join(".reims-restore.lock");
    #[cfg(windows)]
    {
        use windows_sys::Win32::Foundation::ERROR_SHARING_VIOLATION;
        for error in [
            fs::rename(&lock, dir.join("moved.lock")).unwrap_err(),
            fs::remove_file(&lock).unwrap_err(),
        ] {
            assert_eq!(error.raw_os_error(), Some(ERROR_SHARING_VIOLATION as i32));
        }
    }
    let busy = restore_error(&missing, &dir);
    assert!(
        busy.contains(&format!("another restore is using {}", dir.display())),
        "{busy}"
    );
    assert!(!busy.contains("Reading the IPSW"), "{busy}");
    assert!(holder.0.try_wait().unwrap().is_none());
    assert!(lock.is_file());
    assert_eq!(fs::read(&part).unwrap(), PART);
    assert_eq!(fs::read_dir(&dir).unwrap().count(), 2);

    let other = restore_error(&missing, &root.join("other"));
    assert!(
        other.contains("Reading the IPSW")
            && other.contains(&format!("open {}", missing.display())),
        "{other}"
    );

    holder.0.kill().unwrap();
    assert!(!holder.0.wait().unwrap().success());
    assert!(lock.is_file());
    let retry = restore_error(&missing, &dir);
    assert!(
        retry.contains("Reading the IPSW")
            && retry.contains(&format!("open {}", missing.display())),
        "{retry}"
    );
    assert_eq!(fs::read(&part).unwrap(), PART);

    let ipsw = root.join("manifest.ipsw");
    manifest_only_ipsw(&ipsw);
    let retry = restore_error(&ipsw, &dir);
    assert!(retry.contains("disk is too small"), "{retry}");
    let disk = dir.join(pipeline::DISK);
    fs::rename(&part, &disk).unwrap();
    let published = restore_error(&ipsw, &dir);
    assert!(published.contains("already holds disk.img"), "{published}");
    assert_eq!(fs::read(disk).unwrap(), PART);
    fs::remove_dir_all(root).unwrap();
}
