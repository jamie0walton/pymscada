# Useful

## VS Code Server Memory Lockups

Symptom: after the client has been away, the VM hangs with both CPUs at 100% and the KVM console unusable. Cause found in the journal: the guest runs out of RAM and swap (4 GB RAM, 1.1 GB swap) and thrashes. Most memory is VS Code server node processes, and a reconnect can start a second set. The kernel OOM killer fires too late to help.

### Read the previous boot

The journal is persistent. `sudo` is not installed, so run as root with `su -`. `-b -1` is the previous boot, `-b -2` the one before.

```
journalctl --list-boots
journalctl -b -1 -q --no-pager -n 60 -o short-iso
journalctl -k -b -1 -q --no-pager | grep -iE "oom|out of memory|hung task|soft lockup|killed process"
```

Look for `Out of memory: Killed process` and `systemd-journald: Under memory pressure` in the last lines before the reboot.

### Top memory users

```
ps -eo pid,ppid,user:10,rss,pcpu,etime,args --sort=-rss | awk 'NR==1{print;next} {$4=int($4/1024)"M"; print}' | cut -c1-160 | head -16
systemctl status user-1000.slice --no-pager | grep -E "Memory|Tasks"
```

### atop and earlyoom

atop records per process CPU, memory and disk every 30 seconds. earlyoom kills the largest process when free RAM and swap are both low, before the system thrashes.

```
apt install -y atop earlyoom
sed -i 's/^LOGINTERVAL=.*/LOGINTERVAL=30/' /etc/default/atop
systemctl restart atop
systemctl enable --now earlyoom
systemctl is-active atop earlyoom
```

Replay after a lockup, then press `m` to sort by memory and `t` to step forward in time:

```
atop -r /var/log/atop/atop_YYYYMMDD
```

### User slice memory cap

The VS Code server, its terminals and SSH sessions run in `user-1000.slice`. Capping it keeps memory for the OS and root logins. `MemoryHigh` throttles and reclaims, `MemoryMax` is the hard limit and OOM kills inside the slice only. The setting is persistent, written to `/etc/systemd/system.control/`.

Guest at 4 GB:

```
systemctl set-property user-1000.slice MemoryHigh=2500M MemoryMax=3G
```

Guest at 8 GB:

```
systemctl set-property user-1000.slice MemoryHigh=5G MemoryMax=6G
systemctl show user-1000.slice -p MemoryHigh -p MemoryMax
```

Processes started by hand from a login session, such as pymscada, are in this slice and count against the cap.

### KVM guest memory, 4 GB normal and 8 GB maximum

Run on the libvirt host, not the guest. Domain name `deb13sc`. The guest has `virtio_balloon` loaded. With `autodeflate` the guest gives the balloon memory back instead of OOM killing. `freePageReporting` returns unused guest pages to the host.

Check current values:

```
virsh dominfo deb13sc
virsh dumpxml deb13sc | grep -iE "<memory|<currentMemory|memballoon|memtune"
```

Set the maximum to 8 GB and current to 4 GB, and enable the balloon options:

```
virsh setmaxmem deb13sc 8G --config
virsh setmem deb13sc 4G --config
virsh dumpxml --inactive deb13sc | sed "s|<memballoon model='virtio'>|<memballoon model='virtio' autodeflate='on' freePageReporting='on'>|" > /tmp/deb13sc.xml
virsh define /tmp/deb13sc.xml
virsh dumpxml --inactive deb13sc | grep -iE "<memory|<currentMemory|memballoon"
```

The maximum cannot change while running. Do a full `virsh shutdown deb13sc`, wait for it to stop, then `virsh start deb13sc`. A reboot from inside the guest is not enough.

Resize live, within the maximum:

```
virsh setmem deb13sc 8G --live
virsh setmem deb13sc 4G --live
```

Ballooning up needs free RAM on the host. Raise the user slice cap to match, see above.
