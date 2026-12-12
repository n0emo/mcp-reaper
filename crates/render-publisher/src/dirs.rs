use rustix::fs::{self, AtFlags, Dir, FileType, Mode, OFlags};
use rustix::io::Errno;
use std::collections::HashMap;
use std::ffi::OsStr;
use std::fs::File;
use std::io::{Error, Result};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::rc::Rc;

pub type Identity = (u64, u64);

// dev_t is signed on Darwin and unsigned on Linux.
#[allow(clippy::unnecessary_cast)]
fn stat_identity(info: &fs::Stat) -> Identity {
    (info.st_dev as u64, info.st_ino as u64)
}

pub fn identity(file: &File) -> Result<Identity> {
    Ok(stat_identity(&fs::fstat(file)?))
}

pub fn entry(parent: &File, name: impl AsRef<OsStr>) -> Result<Option<Identity>> {
    match fs::statat(parent, name.as_ref(), AtFlags::SYMLINK_NOFOLLOW) {
        Ok(info) => Ok(Some(stat_identity(&info))),
        Err(Errno::NOENT) => Ok(None),
        Err(e) => Err(e.into()),
    }
}

pub fn require(parent: &File, name: impl AsRef<OsStr>, expected: Identity) -> Result<()> {
    if entry(parent, name)? != Some(expected) {
        return Err(Error::other(
            "A verified render file or directory was replaced.",
        ));
    }
    Ok(())
}

pub fn directory(parent: impl std::os::fd::AsFd, name: impl AsRef<OsStr>) -> Result<File> {
    Ok(fs::openat(
        parent,
        name.as_ref(),
        OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
        Mode::empty(),
    )?
    .into())
}

pub fn private_dir(parent: &File, name: &str) -> Result<File> {
    fs::mkdirat(parent, name, Mode::RWXU)?;
    directory(parent, name)
}

pub fn regular(parent: &File, name: impl AsRef<OsStr>) -> Result<File> {
    let file = File::from(fs::openat(
        parent,
        name.as_ref(),
        OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::empty(),
    )?);
    if !file.metadata()?.is_file() {
        return Err(Error::other("Expected a regular render file."));
    }
    Ok(file)
}

pub fn create(parent: &File, name: &str) -> Result<File> {
    Ok(fs::openat(
        parent,
        name,
        OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::CLOEXEC,
        Mode::RUSR | Mode::WUSR,
    )?
    .into())
}

// A path is only a cache key. Every lookup verifies each edge from the
// pinned root, and all mutations use the original directory descriptors.
pub struct Tree {
    root: Rc<File>,
    children: HashMap<PathBuf, Rc<File>>,
    dirty: Vec<Rc<File>>,
}

impl Tree {
    pub fn new(root: Rc<File>) -> Self {
        Self {
            root,
            children: HashMap::new(),
            dirty: Vec::new(),
        }
    }

    pub fn locate(&mut self, relative: &Path, create: bool) -> Result<Rc<File>> {
        let mut parent = self.root.clone();
        let mut key = PathBuf::new();
        for name in relative {
            key.push(name);
            let child = match self.children.get(&key) {
                Some(child) => child.clone(),
                None if create => {
                    match fs::mkdirat(&parent, name, Mode::RWXU) {
                        Ok(()) => self.dirty.push(parent.clone()),
                        Err(Errno::EXIST) => (),
                        Err(e) => return Err(e.into()),
                    }
                    let child = Rc::new(directory(&parent, name)?);
                    self.children.insert(key.clone(), child.clone());
                    child
                }
                None => return Err(Error::other("Unverified render directory.")),
            };
            require(&parent, name, identity(&child)?)?;
            parent = child;
        }
        Ok(parent)
    }

    pub fn sync(&self) -> Result<()> {
        for parent in self.dirty.iter().rev() {
            fs::fsync(parent)?;
        }
        Ok(())
    }
}

// Only the private audio tree may contain arbitrary renderer-created files.
// Never follow a link, including links inside unexpected subdirectories.
pub fn remove_audio(parent: &File, name: &OsStr, dir: &File, depth: usize) -> Result<()> {
    if depth > 256 {
        return Err(Error::other("Render staging is too deeply nested."));
    }
    require(parent, name, identity(dir)?)?;
    for item in Dir::read_from(dir)? {
        let item = item?;
        let name = OsStr::from_bytes(item.file_name().to_bytes());
        if name == "." || name == ".." {
            continue;
        }
        let info = fs::statat(dir, name, AtFlags::SYMLINK_NOFOLLOW)?;
        if FileType::from_raw_mode(info.st_mode) == FileType::Directory {
            let child = directory(dir, name)?;
            if identity(&child)? != stat_identity(&info) {
                return Err(Error::other("Render staging directory changed."));
            }
            remove_audio(dir, name, &child, depth + 1)?;
        } else {
            fs::unlinkat(dir, name, AtFlags::empty())?;
        }
    }
    require(parent, name, identity(dir)?)?;
    fs::unlinkat(parent, name, AtFlags::REMOVEDIR)?;
    Ok(())
}
