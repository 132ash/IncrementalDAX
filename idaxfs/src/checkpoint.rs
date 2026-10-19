//! Crash-recoverable sealing: journal intent, revoke the owned writer, register
//! the immutable inode, then atomically publish the new view.
use crate::{durable::{read_json,sync_dir,write_json,Lock},instance::Instance,shared_pages::SharedPageStore,view::{Address,ViewIndex},writable::WritableLayer,PAGE_SIZE};
use anyhow::{bail,ensure,Context,Result};
use serde::{Deserialize,Serialize};
use std::{collections::BTreeMap,fs,path::{Path,PathBuf},os::unix::fs::PermissionsExt};

#[derive(Clone,Copy,Debug,PartialEq,Eq)]
pub enum SealFault { AfterFlush, AfterFreeze, AfterRegister, BeforePublish, AfterPublish }
#[derive(Serialize,Deserialize)]
struct Intent { base:ViewIndex,pages:BTreeMap<u64,u64>,sealed_path:PathBuf,fresh_path:PathBuf,source_ref:String }
#[derive(Serialize,Deserialize)]
struct Published { view:ViewIndex,fresh_path:PathBuf }
fn inject(requested:Option<SealFault>,point:SealFault)->Result<()> {if requested==Some(point){bail!("injected seal failure at {point:?}");}Ok(())}
fn fresh(directory:&Path)->Result<WritableLayer> {
    for generation in 0u64.. {
        let path=directory.join(format!("upper-{generation}.block"));
        if !path.exists(){return WritableLayer::create(path);}
    }
    unreachable!()
}
impl Instance {
    pub fn seal(&mut self)->Result<ViewIndex> {self.seal_with_fault(None)}
    pub fn seal_with_fault(&mut self,fault:Option<SealFault>)->Result<ViewIndex> {
        ensure!(!self.pending,"checkpoint recovery required");
        if self.upper.page_count()==0 {return Ok(self.view.clone());}
        self.upper.flush()?;inject(fault,SealFault::AfterFlush)?;
        let next=fresh(&self.directory)?;
        let intent=Intent{base:self.view.clone(),pages:self.upper.pages.clone(),sealed_path:fs::canonicalize(&self.upper.path)?,fresh_path:next.path.clone(),source_ref:format!("sealed:{}",fs::canonicalize(&self.upper.path)?.display())};
        // Set pending before writing the journal: an fsync error after rename
        // is ambiguous, and must never permit continued writes to this inode.
        self.pending=true;
        write_json(&self.directory.join("seal.json"),&intent)?;
        let old=std::mem::replace(&mut self.upper,next);
        old.file.set_permissions(fs::Permissions::from_mode(0o444))?;old.file.sync_all()?;
        drop(old); // no owned writable descriptor remains when catalog sees it
        inject(fault,SealFault::AfterFreeze)?;
        self.finish_seal(&intent,fault)
    }
    fn finish_seal(&mut self,intent:&Intent,fault:Option<SealFault>)->Result<ViewIndex> {
        let catalog=self.store.preparer().catalog();
        let id=catalog.register_layer(&intent.source_ref,&intent.sealed_path)?;
        inject(fault,SealFault::AfterRegister)?;
        let mut view=intent.base.clone();
        for (&page,&offset) in &intent.pages {
            let length=PAGE_SIZE.min(view.len()-page*PAGE_SIZE);
            view=view.apply(page*PAGE_SIZE,length,Address::Layer{id,offset})?;
        }
        inject(fault,SealFault::BeforePublish)?;
        write_json(&self.directory.join("published.json"),&Published{view:view.clone(),fresh_path:intent.fresh_path.clone()})?;
        inject(fault,SealFault::AfterPublish)?;
        self.view=view.clone();
        fs::remove_file(self.directory.join("seal.json"))?;sync_dir(&self.directory)?;
        self.pending=false;Ok(view)
    }
    /// Replays an interrupted seal. It never rolls back into the old writable
    /// inode after registration. Retry always converges on the same source_ref.
    pub fn recover_seal(&mut self)->Result<ViewIndex> {
        ensure!(self.pending,"no interrupted seal");
        if !self.directory.join("seal.json").try_exists()? {
            // Intent was never renamed, or completed publication already
            // removed it before directory fsync failed. Both in-memory states
            // still own the correct upper; no frozen inode is reopened here.
            self.pending=false;
            return Ok(self.view.clone());
        }
        let intent:Intent=read_json(&self.directory.join("seal.json"))?;
        if self.upper.path != intent.fresh_path {
            // Journal fsync may have failed before the in-memory writer switch.
            ensure!(fs::metadata(&intent.fresh_path)?.len()==0,"fresh upper is not empty");
            let next=WritableLayer::open_empty(&intent.fresh_path)?;
            let old=std::mem::replace(&mut self.upper,next);drop(old);
        }
        fs::set_permissions(&intent.sealed_path,fs::Permissions::from_mode(0o444))?;
        fs::File::open(&intent.sealed_path)?.sync_all()?;
        self.finish_seal(&intent,None)
    }
    /// Opens only a checkpoint publication or in-flight seal. Uncheckpointed
    /// writes in an existing nonempty fresh upper are explicitly rejected.
    pub fn recover(directory:impl AsRef<Path>,store:SharedPageStore)->Result<Self> {
        let directory=fs::canonicalize(directory)?;
        let owner=Lock::try_exclusive(&directory.join("instance.lock"))?.context("instance already open")?;
        let intent_path=directory.join("seal.json");
        if intent_path.exists(){
            let intent:Intent=read_json(&intent_path)?;
            let upper=WritableLayer::open_empty(&intent.fresh_path)?;
            let mut instance=Self{view:intent.base.clone(),store,upper,directory,pending:true,_owner:owner};
            instance.recover_seal()?;Ok(instance)
        }else{
            let published:Published=read_json(&directory.join("published.json"))?;
            let upper=WritableLayer::open_empty(&published.fresh_path)?;
            Ok(Self{view:published.view,store,upper,directory,pending:false,_owner:owner})
        }
    }
}
