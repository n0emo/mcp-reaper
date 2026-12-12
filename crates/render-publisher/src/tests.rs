use super::*;
use serde_json::json;
use std::fs::{self, read, read_to_string, write};
use std::os::unix::fs::symlink;
use std::thread;

const DATA: &[u8] = b"rendered samples";
const TOKEN: &str = "mcp-render-test";

struct Case {
    _temp: tempfile::TempDir,
    tx: PathBuf,
    output: PathBuf,
    journal: PathBuf,
    outside: PathBuf,
    candidate: Value,
}

impl Case {
    fn new() -> Self {
        let temp = tempfile::tempdir().unwrap();
        let base = temp.path().canonicalize().unwrap();
        let tx = base.join("transaction");
        let output = base.join("output");
        let outside = base.join("outside");
        let journal = base.join("job.json");
        fs::create_dir(&tx).unwrap();
        fs::create_dir(&outside).unwrap();
        write(outside.join("first"), "sentinel").unwrap();
        let mut candidate = json!({
            "render_transaction": TOKEN, "state": "running", "job_id": "job",
            "session_id": "session", "instance_id": "instance", "project_id": "project"
        });
        write(&journal, candidate.to_string()).unwrap();
        candidate["state"] = json!("completed");
        let file = json!({"bytes": DATA.len(), "sha256": format!("{:x}", Sha256::digest(DATA))});
        candidate["render_files"] = json!([file, file]);
        let request = json!({
            "binding": "bound\n", "token": TOKEN, "directory": output, "journal": journal,
            "relative": ["child/first", "child/second"],
            "deadline": SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs() + 15
        });
        write(tx.join("request.json"), request.to_string()).unwrap();
        Self {
            _temp: temp,
            tx,
            output,
            journal,
            outside,
            candidate,
        }
    }

    fn status(&self) -> String {
        read_to_string(self.tx.join("status")).unwrap_or_default()
    }

    fn launch(&self) -> thread::JoinHandle<Result<(), String>> {
        self.launch_with(|_| {})
    }

    fn launch_with(&self, after_link: fn(&mut Worker)) -> thread::JoinHandle<Result<(), String>> {
        let tx = self.tx.clone();
        let worker = thread::spawn(move || {
            let mut worker = load(&tx).unwrap();
            worker.after_link = after_link;
            worker.execute().map_err(|e| e.to_string())
        });
        let until = Instant::now() + Duration::from_secs(5);
        while self.status().is_empty() && Instant::now() < until && !worker.is_finished() {
            sleep(Duration::from_millis(5));
        }
        assert_eq!(self.status(), "bound\nready\n");
        let audio = self.tx.join("audio");
        for name in ["child/first", "child/second", "unexpected"] {
            write(audio.join(name), DATA).unwrap();
        }
        symlink(&self.outside, audio.join("foreign")).unwrap();
        write(self.tx.join("candidate.json"), self.candidate.to_string()).unwrap();
        worker
    }

    fn finish(&self, worker: thread::JoinHandle<Result<(), String>>, expected: &str) {
        write(self.tx.join("go"), "").unwrap();
        worker.join().unwrap().unwrap();
        assert!(
            self.status().starts_with(&format!("bound\n{expected}\n")),
            "{}",
            self.status()
        );
        assert_eq!(read(self.outside.join("first")).unwrap(), b"sentinel");
        if expected != "uncertain" {
            assert!(!self.tx.join("audio").exists());
            assert!(!self.output.join("child/.mcp-render-test").exists());
        }
    }
}

#[test]
fn digest_failure_rolls_back_then_retry_commits_exact_candidate() {
    let mut case = Case::new();
    let good = case.candidate.clone();
    case.candidate["render_files"][1]["sha256"] = json!("incorrect");
    case.finish(case.launch(), "failed");
    assert!(!case.output.join("child/first").exists());
    assert!(read_to_string(&case.journal).unwrap().contains("running"));
    for name in ["go", "status"] {
        fs::remove_file(case.tx.join(name)).unwrap();
    }
    case.candidate = good;
    case.finish(case.launch(), "committed");
    assert_eq!(case.status(), "bound\ncommitted\n");
    assert_eq!(
        read_to_string(&case.journal).unwrap(),
        case.candidate.to_string()
    );
    for name in ["first", "second"] {
        assert_eq!(read(case.output.join("child").join(name)).unwrap(), DATA);
    }
}

#[test]
fn late_identical_collision_is_never_owned() {
    let case = Case::new();
    let worker = case.launch();
    let second = case.output.join("child/second");
    write(&second, DATA).unwrap();
    let foreign = File::open(&second).unwrap();
    case.finish(worker, "failed");
    assert!(!case.output.join("child/first").exists());
    assert_eq!(
        identity(&File::open(second).unwrap()).unwrap(),
        identity(&foreign).unwrap()
    );
}

#[test]
fn rejects_symlink_at_preflight_and_parent_swap_after_ready() {
    let case = Case::new();
    symlink(&case.outside, &case.output).unwrap();
    run(&case.tx).unwrap();
    assert!(case.status().starts_with("bound\nfailed\n"));
    assert!(!case.outside.join("child").exists());

    let case = Case::new();
    let worker = case.launch();
    let child = case.output.join("child");
    fs::rename(&child, case.output.join("moved")).unwrap();
    symlink(&case.outside, &child).unwrap();
    case.finish(worker, "failed");
    assert!(!case.output.join("moved/first").exists());
}

#[test]
fn cancellation_and_deadline_between_links_undo_first_output() {
    let hooks: [fn(&mut Worker); 2] = [
        |worker| {
            create(&worker.tx, "cancel").unwrap();
        },
        |worker| worker.deadline = Instant::now(),
    ];
    for hook in hooks {
        let case = Case::new();
        case.finish(case.launch_with(hook), "failed");
        assert!(case.status().contains("cancelled"));
        assert!(!case.output.join("child/first").exists());
        assert!(!case.output.join("child/second").exists());
    }
}

#[test]
fn rollback_uses_pinned_parent_after_directory_move() {
    let case = Case::new();
    let worker = case.launch_with(|worker| {
        let output = Path::new(&worker.request.directory);
        fs::rename(output.join("child"), output.join("moved")).unwrap();
        symlink(
            output.parent().unwrap().join("outside"),
            output.join("child"),
        )
        .unwrap();
    });
    case.finish(worker, "failed");
    assert_eq!(fs::read_dir(case.output.join("moved")).unwrap().count(), 0);
    assert!(!case.outside.join("second").exists());
}

#[test]
fn staged_symlink_cannot_substitute_even_matching_audio() {
    let case = Case::new();
    let worker = case.launch();
    let second = case.tx.join("audio/child/second");
    fs::remove_file(&second).unwrap();
    symlink("first", second).unwrap();
    case.finish(worker, "failed");
    assert!(!case.output.join("child/first").exists());
    assert!(!case.output.join("child/second").exists());
}

#[test]
fn failed_quarantine_retains_output_stage_and_proof() {
    let case = Case::new();
    let worker = case.launch_with(|worker| {
        let buffer = &worker.buffers[&worker.owned[0].0];
        create(&buffer.storage, "0.rollback").unwrap();
        create(&worker.tx, "cancel").unwrap();
    });
    case.finish(worker, "uncertain");
    assert!(case.status().contains("rollback could not be proven"));
    assert_eq!(read(case.output.join("child/first")).unwrap(), DATA);
    assert!(case.output.join("child/.mcp-render-test/0").exists());
    assert!(case.tx.join("audio").exists());
}

#[test]
fn wrong_active_owner_rolls_back_both_outputs() {
    let mut case = Case::new();
    case.candidate["project_id"] = json!("another");
    case.finish(case.launch(), "failed");
    assert!(case.status().contains("does not authorize"));
    assert!(!case.output.join("child/first").exists());
    assert!(!case.output.join("child/second").exists());
}

#[test]
fn cancel_before_go_waits_for_renderer_release() {
    let case = Case::new();
    let worker = case.launch();
    for name in ["renderer", "cancel"] {
        write(case.tx.join(name), "").unwrap();
    }
    sleep(Duration::from_millis(100));
    assert!(case.tx.join("audio").exists());
    write(case.tx.join("release"), "").unwrap();
    worker.join().unwrap().unwrap();
    assert!(case.status().starts_with("bound\nfailed\n"));
    assert!(!case.tx.join("audio").exists());
}

#[test]
fn rejects_expired_request_and_traversal_before_creating_outputs() {
    for (field, value) in [
        ("deadline", json!(0)),
        ("relative", json!(["../escape"])),
        ("token", json!("../bad")),
    ] {
        let case = Case::new();
        let request = case.tx.join("request.json");
        let mut data: Value = serde_json::from_slice(&read(&request).unwrap()).unwrap();
        data[field] = value;
        write(request, data.to_string()).unwrap();
        run(&case.tx).unwrap();
        assert!(case.status().starts_with("bound\nfailed\n"));
        assert!(!case.output.exists());
    }
}

#[test]
fn substituted_stage_retains_evidence() {
    let case = Case::new();
    let worker = case.launch();
    fs::rename(case.tx.join("audio"), case.tx.join("moved")).unwrap();
    symlink(&case.outside, case.tx.join("audio")).unwrap();
    case.finish(worker, "uncertain");
    assert!(case.tx.join("moved/child/first").exists());
}

#[test]
fn rollback_preserves_foreign_replacement_and_occupied_quarantine() {
    let case = Case::new();
    let parent = Rc::new(directory(CWD, &case.tx).unwrap());
    let storage = private_dir(&parent, "buffer").unwrap();
    let id = identity(&create(&storage, "0").unwrap()).unwrap();
    let copy = CopyFile {
        source: "0".into(),
        destination: "output".into(),
        id,
    };
    let buffer = Buffer {
        parent,
        storage,
        name: "buffer".into(),
        copies: vec![],
    };
    let output = case.tx.join("output");
    write(&output, "foreign").unwrap();
    buffer.rollback(&copy).unwrap();
    assert_eq!(read(&output).unwrap(), b"foreign");
    fs::remove_file(&output).unwrap();
    fs::hard_link(case.tx.join("buffer/0"), &output).unwrap();
    let held = case.tx.join("buffer/0.rollback");
    write(&held, "occupied").unwrap();
    assert!(buffer.rollback(&copy).is_err());
    assert!(output.exists());
    assert_eq!(read(held).unwrap(), b"occupied");
}

#[test]
fn removed_transaction_stops_an_idle_publisher() {
    let case = Case::new();
    let worker = case.launch();
    fs::remove_dir_all(&case.tx).unwrap();
    let until = Instant::now() + Duration::from_secs(2);
    while !worker.is_finished() && Instant::now() < until {
        sleep(Duration::from_millis(10));
    }
    assert!(worker.is_finished());
    assert!(worker.join().unwrap().is_err());
    assert_eq!(read(case.outside.join("first")).unwrap(), b"sentinel");
}
