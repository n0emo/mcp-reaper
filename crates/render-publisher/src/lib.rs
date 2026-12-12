#![cfg(unix)]
#![forbid(unsafe_code)]

//! POSIX worker for a single bridge-managed render transaction.
mod dirs;
use dirs::*;
use rustix::fs::{self, AtFlags, CWD};
use rustix::io::Errno;
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::fs::File;
use std::io::{BufReader, Error, Read, Result as IoResult, Write};
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::thread::sleep;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const POLL: Duration = Duration::from_millis(25);

#[derive(Deserialize)]
struct Request {
    binding: String,
    token: String,
    directory: String,
    relative: Vec<String>,
    journal: PathBuf,
    deadline: f64,
}

struct Worker {
    tx: File,
    request: Request,
    deadline: Instant,
    stage: Option<Rc<File>>,
    buffers: HashMap<Identity, Buffer>,
    owned: Vec<(Identity, usize)>,
    committed: bool,
    #[cfg(test)]
    after_link: fn(&mut Worker),
}

struct Buffer {
    parent: Rc<File>,
    name: String,
    storage: File,
    copies: Vec<CopyFile>,
}

struct CopyFile {
    source: String,
    destination: String,
    id: Identity,
}

impl Buffer {
    fn verify(&self) -> IoResult<()> {
        require(&self.parent, &self.name, identity(&self.storage)?)
    }

    fn remove(&self) -> IoResult<()> {
        self.verify()?;
        for copy in &self.copies {
            require(&self.storage, &copy.source, copy.id)?;
            fs::unlinkat(&self.storage, &copy.source, AtFlags::empty())?;
        }
        self.verify()?;
        fs::unlinkat(&*self.parent, &self.name, AtFlags::REMOVEDIR)?;
        Ok(())
    }

    fn rollback(&self, copy: &CopyFile) -> IoResult<()> {
        let parent = &*self.parent;
        let name = &copy.destination;
        if entry(parent, name)? != Some(copy.id) {
            return Ok(());
        }
        require(&self.storage, &copy.source, copy.id)?;
        // Quarantine before unlinking. If another writer won the race,
        // restore their entry exclusively or retain the evidence on conflict.
        let held = format!("{}.rollback", copy.source);
        #[cfg(any(target_os = "linux", target_os = "android", target_vendor = "apple"))]
        let moved = fs::renameat_with(
            parent,
            name,
            &self.storage,
            &held,
            fs::RenameFlags::NOREPLACE,
        );
        #[cfg(not(any(target_os = "linux", target_os = "android", target_vendor = "apple")))]
        let moved = {
            if entry(&self.storage, &held)?.is_some() {
                return Err(Error::other("Rollback quarantine occupied."));
            }
            fs::renameat(parent, name, &self.storage, &held)
        };
        match moved {
            Err(Errno::NOENT) => return Ok(()),
            other => other?,
        }
        if entry(&self.storage, &held)? != Some(copy.id) {
            fs::linkat(&self.storage, &held, parent, name, AtFlags::empty())?;
        }
        fs::unlinkat(&self.storage, &held, AtFlags::empty())?;
        fs::fsync(parent)?;
        Ok(())
    }
}

fn read_record(file: &File) -> IoResult<Value> {
    Ok(serde_json::from_reader(BufReader::new(file))?)
}

fn safe_component(name: &str) -> bool {
    !matches!(name, "" | "." | "..") && !name.contains(['/', '\0'])
}

impl Worker {
    fn report(&self, state: &str, detail: &str) -> IoResult<()> {
        let mut status = create(&self.tx, "status.tmp")?;
        write!(
            status,
            "{}{}\n{}",
            self.request.binding,
            state,
            detail.chars().take(2048).collect::<String>()
        )?;
        drop(status);
        fs::renameat(&self.tx, "status.tmp", &self.tx, "status")?;
        Ok(())
    }

    fn checkpoint(&self) -> IoResult<()> {
        if entry(&self.tx, "cancel")?.is_some()
            || Instant::now() >= self.deadline
            || entry(&self.tx, "request.json")?.is_none()
        {
            return Err(Error::other(
                "Render publication was cancelled or reached its deadline.",
            ));
        }
        Ok(())
    }

    fn prepare_copy(
        &mut self,
        parent: Rc<File>,
        name: &str,
        index: usize,
    ) -> IoResult<(Identity, usize, File)> {
        let key = identity(&parent)?;
        let slot = self.buffers.entry(key);
        let buffer = match slot {
            std::collections::hash_map::Entry::Occupied(slot) => slot.into_mut(),
            std::collections::hash_map::Entry::Vacant(slot) => {
                let name = format!(".{}", self.request.token);
                let storage = private_dir(&parent, &name)?;
                slot.insert(Buffer {
                    parent,
                    name,
                    storage,
                    copies: vec![],
                })
            }
        };
        buffer.verify()?;
        let source = index.to_string();
        let file = create(&buffer.storage, &source)?;
        let position = buffer.copies.len();
        buffer.copies.push(CopyFile {
            source,
            destination: name.to_owned(),
            id: identity(&file)?,
        });
        Ok((key, position, file))
    }

    fn copy_verified(&self, mut source: File, mut target: File, metadata: &Value) -> IoResult<()> {
        let mut hash = Sha256::new();
        let mut size = 0u64;
        let mut block = vec![0; 1024 * 1024];
        loop {
            self.checkpoint()?;
            let n = source.read(&mut block)?;
            if n == 0 {
                break;
            }
            target.write_all(&block[..n])?;
            hash.update(&block[..n]);
            size += n as u64;
        }
        fs::fsync(&target)?;
        if metadata["bytes"] != size || metadata["sha256"] != format!("{:x}", hash.finalize()) {
            return Err(Error::other("A staged output changed after verification."));
        }
        Ok(())
    }

    fn publish(&mut self) -> IoResult<()> {
        let config = &self.request;
        let absolute = Path::new(&config.directory);
        let root = absolute
            .strip_prefix("/")
            .map_err(|_| Error::other("Expected an absolute render directory."))?
            .to_owned();
        if !safe_component(&config.token)
            || config.directory.contains('\0')
            || config.directory.split('/').any(|s| matches!(s, "." | ".."))
            || config.relative.is_empty()
            || config
                .relative
                .iter()
                .any(|p| !p.split('/').all(safe_component))
        {
            return Err(Error::other("Unsafe render path or token."));
        }
        let journal = config.journal.clone();
        let jobs_path = journal
            .parent()
            .ok_or_else(|| Error::other("Missing journal directory."))?;
        let job_name = journal
            .file_name()
            .ok_or_else(|| Error::other("Missing journal name."))?;
        let jobs = directory(CWD, jobs_path)?;
        let mut outputs = Tree::new(Rc::new(directory(CWD, "/")?));
        let paths: Vec<_> = config
            .relative
            .iter()
            .map(|path| {
                let (parent, name) = path.rsplit_once('/').unwrap_or(("", path));
                (PathBuf::from(parent), name.to_owned())
            })
            .collect();

        for (dir, name) in &paths {
            self.checkpoint()?;
            let parent = outputs.locate(&root.join(dir), true)?;
            if entry(&parent, name)?.is_some() {
                return Err(Error::other("Render target already exists."));
            }
        }
        let audio = Rc::new(private_dir(&self.tx, "audio")?);
        self.stage = Some(audio.clone());
        let mut staged = Tree::new(audio.clone());
        for (dir, _) in &paths {
            staged.locate(dir, true)?;
        }
        self.report("ready", "")?;
        while entry(&self.tx, "go")?.is_none() {
            self.checkpoint()?;
            sleep(POLL);
        }
        self.checkpoint()?;
        let prepared = regular(&self.tx, "candidate.json")?;
        let record = read_record(&prepared)?;
        fs::fsync(&prepared)?;
        if record["render_transaction"] != config.token || record["state"] != "completed" {
            return Err(Error::other(
                "The prepared render job identity did not match.",
            ));
        }
        let files = record["render_files"]
            .as_array()
            .filter(|v| v.len() == paths.len())
            .ok_or_else(|| {
                Error::other("The prepared render result did not describe every output.")
            })?;

        for (index, (dir, name)) in paths.iter().enumerate() {
            self.checkpoint()?;
            let destination = root.join(dir);
            let parent = outputs.locate(&destination, false)?;
            require(&self.tx, "audio", identity(&audio)?)?;
            let source = regular(&*staged.locate(dir, false)?, name)?;
            let (key, position, target) = self.prepare_copy(parent, name, index)?;
            self.copy_verified(source, target, &files[index])?;
            self.checkpoint()?;
            outputs.locate(&destination, false)?;
            let buffer = &self.buffers[&key];
            buffer.verify()?;
            let copy = &buffer.copies[position];
            require(&buffer.storage, &copy.source, copy.id)?;
            fs::linkat(
                &buffer.storage,
                &copy.source,
                &*buffer.parent,
                name,
                AtFlags::empty(),
            )?;
            self.owned.push((key, position));
            #[cfg(test)]
            (self.after_link)(self);
        }
        for buffer in self.buffers.values() {
            fs::fsync(&*buffer.parent)?;
        }
        outputs.sync()?;
        for ((dir, name), (key, position)) in paths.iter().zip(&self.owned) {
            self.checkpoint()?;
            outputs.locate(&root.join(dir), false)?;
            let buffer = &self.buffers[key];
            let copy = &buffer.copies[*position];
            buffer.verify()?;
            require(&buffer.storage, &copy.source, copy.id)?;
            require(&buffer.parent, name, copy.id)?;
        }
        self.checkpoint()?;
        let active = regular(&jobs, job_name)?;
        let current = read_record(&active)?;
        if !matches!(current["state"].as_str(), Some("running" | "cancelling"))
            || [
                "render_transaction",
                "job_id",
                "session_id",
                "instance_id",
                "project_id",
            ]
            .iter()
            .any(|&key| !record[key].is_string() || current[key] != record[key])
        {
            return Err(Error::other(
                "The active job journal does not authorize this publication.",
            ));
        }
        if identity(&directory(CWD, jobs_path)?)? != identity(&jobs)? {
            return Err(Error::other(
                "The render job journal directory was replaced.",
            ));
        }
        require(&jobs, job_name, identity(&active)?)?;
        require(&self.tx, "candidate.json", identity(&prepared)?)?;
        self.checkpoint()?;
        fs::renameat(&self.tx, "candidate.json", &jobs, job_name)?;
        // Beyond this point a failure is uncertain. Never undo published files.
        self.committed = true;
        fs::fsync(&jobs)?;
        Ok(())
    }

    fn cleanup(&self) -> IoResult<()> {
        for buffer in self.buffers.values() {
            buffer.remove()?;
        }
        if let Some(stage) = &self.stage {
            let until = Instant::now() + Duration::from_secs(5);
            while entry(&self.tx, "renderer")?.is_some() && entry(&self.tx, "release")?.is_none() {
                if Instant::now() >= until {
                    return Err(Error::other(
                        "The renderer did not release its staging tree.",
                    ));
                }
                sleep(POLL);
            }
            remove_audio(&self.tx, "audio".as_ref(), stage, 0)?;
        }
        Ok(())
    }

    fn execute(mut self) -> IoResult<()> {
        let (state, detail) = match self.publish() {
            Ok(()) => ("committed", String::new()),
            Err(e) if self.committed => return self.report("uncertain", &e.to_string()),
            Err(e) => {
                for (key, index) in self.owned.iter().rev() {
                    let buffer = &self.buffers[key];
                    if let Err(failure) = buffer.rollback(&buffer.copies[*index]) {
                        return self.report(
                            "uncertain",
                            &format!("{e}; rollback could not be proven: {failure}"),
                        );
                    }
                }
                ("failed", e.to_string())
            }
        };
        if let Err(e) = self.cleanup() {
            return self.report(
                "uncertain",
                &format!("Private render staging retained: {e}"),
            );
        }
        self.report(state, &detail)
    }
}

fn load(transaction: &Path) -> IoResult<Worker> {
    let tx = directory(CWD, transaction)?;
    let request: Request = serde_json::from_reader(BufReader::new(regular(&tx, "request.json")?))?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(Error::other)?
        .as_secs_f64();
    let remaining =
        Duration::try_from_secs_f64((request.deadline - now).max(0.0)).map_err(Error::other)?;
    let deadline = Instant::now()
        .checked_add(remaining)
        .ok_or_else(|| Error::other("Invalid deadline."))?;
    Ok(Worker {
        tx,
        request,
        deadline,
        stage: None,
        buffers: HashMap::new(),
        owned: vec![],
        committed: false,
        #[cfg(test)]
        after_link: |_| {},
    })
}

/// A reported failure or uncertain result is a successful protocol exchange.
/// Return an error only when the worker cannot read the request or report.
pub fn run(transaction: &std::path::Path) -> Result<(), String> {
    load(transaction)
        .and_then(Worker::execute)
        .map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests;
