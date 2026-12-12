#!/usr/bin/env python3
"""Install the M1 device and small integration hooks on pinned Firecracker."""
from pathlib import Path
import difflib
import json
import shutil
import subprocess
from firecracker_memory import install as install_memory

ROOT = Path(__file__).resolve().parents[1]
TREE = ROOT / "vendor/firecracker"
REV = json.loads((ROOT / "config/sources.lock.json").read_text())["firecracker"]["commit"]
LAST = ROOT / "build/integrated/firecracker-integration-last"


def main():
    head = json.loads((TREE / ".git/source.json").read_text())["commit"]
    if head != REV:
        raise SystemExit(f"Expected {REV}, found {head}")
    edits = {}

    def edit(name, old, new):
        if name not in edits:
            edits[name] = subprocess.check_output(["git", "-C", str(TREE), "show", "refs/idax/release:"+name], text=True)
        if edits[name].count(old) != 1:
            raise SystemExit(f"Non-unique integration anchor: {name}: {old[:80]}")
        edits[name] = edits[name].replace(old,new)

    base="src/vmm/src/"
    edit(base+"devices/mod.rs", "pub mod acpi;", "pub mod acpi;\n#[cfg(target_arch = \"x86_64\")]\npub mod idax;")
    edit(base+"device_manager/mod.rs", "pub struct DeviceManager {", "pub struct DeviceManager {\n    #[cfg(target_arch = \"x86_64\")]\n    pub idax: Option<Arc<Mutex<crate::devices::idax::Idax>>>,")
    edit(base+"device_manager/mod.rs", "pci_devices: PciDevices::new(),", "pci_devices: PciDevices::new(),\n            #[cfg(target_arch = \"x86_64\")]\n            idax: None,")
    edit(base+"device_manager/mod.rs", "pub struct DevicesState {", "pub struct DevicesState {\n    #[cfg(target_arch = \"x86_64\")]\n    pub idax: Option<crate::devices::idax::State>,")
    edit(base+"device_manager/mod.rs", "pci_state: self.pci_devices.save(),", "pci_state: self.pci_devices.save(),\n            #[cfg(target_arch = \"x86_64\")]\n            idax: self.idax.as_ref().map(|d| d.lock().unwrap().save()),")
    edit(base+"device_manager/mod.rs", "            pci_devices,\n        };", "            pci_devices,\n            #[cfg(target_arch = \"x86_64\")]\n            idax: None,\n        };")
    edit(base+"device_manager/mod.rs", "            pci_devices,\n        }", "            pci_devices,\n            #[cfg(target_arch = \"x86_64\")]\n            idax: None,\n        }")
    edit(base+"builder.rs", "pub enum StartMicrovmError {", "pub enum StartMicrovmError {\n    /// IDAX device: {0}\n    Idax(#[from] std::io::Error),")
    edit(base+"builder.rs", "    let entry_point = load_kernel", """    #[cfg(target_arch = "x86_64")]
    {
        use std::os::fd::AsRawFd;
        let fds: Vec<_> = vcpus.iter().map(|v| v.kvm_vcpu.fd.as_raw_fd()).collect();
        device_manager.idax = crate::devices::idax::Idax::attach(&vm, event_manager, &fds, None)?;
        if let Some(device) = &device_manager.idax {
            boot_cmdline.insert_str(&device.lock().unwrap().boot_args())?;
        }
    }

    let entry_point = load_kernel""")
    edit(base+"builder.rs", "    let mut vmm = Vmm {\n        instance_info: instance_info.clone(),\n        machine_config: vm_resources.machine_config.clone(),\n        boot_source_config: vm_resources.boot_source.config.clone(),", """    #[cfg(target_arch = "x86_64")]
    {
        use std::os::fd::AsRawFd;
        let fds: Vec<_> = vcpus.iter().map(|v| v.kvm_vcpu.fd.as_raw_fd()).collect();
        device_manager.idax = crate::devices::idax::Idax::attach(
            &vm, event_manager, &fds, microvm_state.device_states.idax.as_ref())
            .map_err(StartMicrovmError::Idax)?;
    }
    let mut vmm = Vmm {
        instance_info: instance_info.clone(),
        machine_config: vm_resources.machine_config.clone(),
        boot_source_config: vm_resources.boot_source.config.clone(),""")
    edit(base+"lib.rs", "pub enum VmmError {", "pub enum VmmError {\n    /// IDAX device: {0}\n    Idax(std::io::Error),")
    edit(base+"lib.rs", "    pub fn resume_vm(&mut self) -> Result<(), VmmError> {", """    pub fn resume_vm(&mut self) -> Result<(), VmmError> {
        #[cfg(target_arch = "x86_64")]
        if let Some(device) = &self.device_manager.idax {
            device.lock().unwrap().resume().map_err(VmmError::Idax)?;
        }""")
    edit(base+"lib.rs", "        self.instance_info.state = VmState::Paused;\n        Ok(())\n    }", """        #[cfg(target_arch = "x86_64")]
        if let Some(device) = &self.device_manager.idax {
            device.lock().unwrap().pause();
        }
        self.instance_info.state = VmState::Paused;
        Ok(())
    }""")
    install_memory(edit, edits, ROOT)
    # Linux 6.19 enables supervisor xstate (CET) even on a non-nested guest.
    # The upstream whitelist omitted IA32_XSS, causing XRSTORS #GP on restore.
    edit(base+"arch/x86_64/msr.rs", "    MSR_RANGE!(MSR_IA32_TSC_DEADLINE),", """    MSR_RANGE!(MSR_IA32_TSC_DEADLINE),
    // XSTATE supervisor mask and dynamically disabled user components.
    MSR_RANGE!(0x0000_0da0), // IA32_XSS
    MSR_RANGE!(0x0000_01c4, 2), // IA32_XFD, IA32_XFD_ERR""")
    seccomp="resources/seccomp/x86_64-unknown-linux-musl.json"
    original=subprocess.check_output(["git","-C",str(TREE),"show","refs/idax/release:"+seccomp],text=True)
    filters=json.loads(original)
    for name in ("vmm","vcpu"):
        rules=filters[name]["filter"]
        rules.append({"syscall":"mmap","comment":"IDAX immutable FD inside reserved aperture",
                      "args":[{"index":2,"type":"dword","op":"eq","val":1},
                              {"index":3,"type":"dword","op":"eq","val":18}]})
        for value in (0x4028aee1,0xc040aed5):
            rules.append({"syscall":"ioctl","comment":"IDAX source registry / bounded prefault",
                          "args":[{"index":1,"type":"dword","op":"eq","val":value}]})
        if name=="vcpu":
            rules.append({"syscall":"madvise","comment":"IDAX read-only source mapping policy"})
            rules.append({"syscall":"mmap","comment":"IDAX unmap through MMU notifier",
                          "args":[{"index":2,"type":"dword","op":"eq","val":1},
                                  {"index":3,"type":"dword","op":"eq","val":50}]})
    filters["vmm"]["filter"].extend([
        {"syscall":"pread64","comment":"Paused final-state pagemap inspection for explicit ZERO export"},
        {"syscall":"fcntl","comment":"IDAX verify received FD access mode",
         "args":[{"index":1,"type":"dword","op":"eq","val":3}]},
        {"syscall":"mmap","comment":"IDAX retired source placeholder",
         "args":[{"index":2,"type":"dword","op":"eq","val":1},
                 {"index":3,"type":"dword","op":"eq","val":50}]}
    ])
    edits[seccomp]=json.dumps(filters,indent=4)+"\n"
    patches=[]
    # Check all hooks before changing any file. Re-running this generator may
    # update our output but must never erase a separate local source edit.
    for name,changed in edits.items():
        original=subprocess.check_output(["git","-C",str(TREE),"show","refs/idax/release:"+name],text=True)
        accepted=[original,changed]
        if (LAST/name).exists():accepted.append((LAST/name).read_text())
        if (TREE/name).read_text() not in accepted:
            raise SystemExit('Unrecognized source edits: '+name)
    for name,changed in edits.items():
        path=TREE/name
        original=subprocess.check_output(["git","-C",str(TREE),"show","refs/idax/release:"+name],text=True)
        # Our hooks may be regenerated after fixing them; preserve any other
        # source edits by requiring an explicit diff review in that case.
        if path.read_text() != changed:
            path.write_text(changed)
        saved=LAST/name;saved.parent.mkdir(parents=True,exist_ok=True);saved.write_text(changed)
        patches.extend(difflib.unified_diff(original.splitlines(True),changed.splitlines(True),
                                           fromfile="a/"+name,tofile="b/"+name))
    shutil.copy2(ROOT/"src/firecracker/idax.rs",TREE/base/"devices/idax.rs")
    (ROOT/"build/integrated/patches/firecracker.patch").write_text("".join(patches))
    print(f"Applied IDAX hooks to {head}")


if __name__=="__main__":
    main()
