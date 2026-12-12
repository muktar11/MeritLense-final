# A9 – Azure cost reduction runbook

Management decision A9 (9 Dec 2026): bring the Azure bill down from about $75 to about $35 a month. The work must be done outside working hours, with a backup, a way to undo it, and a report of the actual cost afterwards.

Azure details were checked read-only on 9 Dec 2026. Run every step in order and record the result in the log at the end before moving on.

## What changes

| Resource | Now | After | Saves / month |
|---|---|---|---|
| VM `meritlense-ui-server` (rg `AZURE_GROUP`, Central US, zone 2) | Standard_D2als_v7, **NVMe** disk controller | Standard_B2als_v2, **SCSI** disk controller | ~$28 |
| OS disk `meritlense-ui-server_OsDisk_1_cbabf8e6e1844eb384e85a59fb071ad6` (30 GB) | Premium SSD P4 | Standard SSD E4 | ~$3 |
| Static Web App `meritlense-ui` (rg `meritlense-ui_group`) | Standard | Free | ~$9 |
| Private DNS zone `privatelink.postgres.database.azure.com` (rg `azure_group`) | exists, 2 VNet links, unused | deleted | ~$0.50 |

These stay the same:
- The static public IP `172.169.233.221`, so DNS and `api.meritlense.com` don't change.
- The VM keeps 4 GB of memory.
- There are no data disks.

Expected downtime: **about 15–30 minutes**, for the VM part only. The Static Web App and DNS zone changes don't take anything offline.

---

## Part A – Before the window (do these in the days before)

### A1. Request B-series v2 vCPU quota ⚠️ BLOCKER

On 9 Dec the quota **"Standard Basv2 Family vCPUs" in Central US was 0 of 0**. Until it's raised, the resize will fail.

Azure portal → **Quotas** → **Compute** → region Central US → "Standard Basv2 Family vCPUs" → request a new limit of **2** (or 4 for headroom). Small requests like this are usually approved automatically within minutes.

Check:

```bash
az vm list-usage -l centralus --query "[?localName=='Standard Basv2 Family vCPUs']" -o table
```

The limit must be ≥ 2.

### A2. Check `/etc/fstab` on the VM

The VM moves from NVMe to SCSI, so disk device names change from `/dev/nvme0n1…` to `/dev/sda…`. If fstab mounts anything by its `/dev/nvme…` name, the VM won't boot after the change.

```bash
cat /etc/fstab
lsblk -o NAME,UUID,MOUNTPOINT
```

- **Pass:** every entry uses `UUID=`, `LABEL=` or `PARTUUID=`. That's the Ubuntu default.
- **Fail:** if any entry uses `/dev/nvme…`, replace it with the matching `UUID=` from `lsblk`, then run `sudo mount -a` (it must print no errors) and check again.

Also check that the SCSI disk driver is present (built into Azure Ubuntu kernels):

```bash
grep -E "CONFIG_HYPERV_STORAGE=" /boot/config-$(uname -r)
```

The output must be `=y` or `=m`.

### A3. Check the Static Web App fits the Free tier

Free tier limits:
- **2 custom domains.** Prod uses exactly 2: `meritlense.com` and `www.meritlense.com`. That's OK.
- **250 MB app size.** Standard allows 500 MB, so check the size of the last deployed build in the UI repo's deploy workflow run.
- **No SLA.** The manager has been told; Free goes ahead unless they object.
- No private endpoints and no custom authentication providers. Neither is in use.

`qa.meritlense.com` already runs on Free with the same app, which is a good sign.

### A4. Confirm the date, time and notice

- Pick a quiet hour, with no demo, acceptance session or candidate interviews booked.
- Tell the manager and anyone on call.
- Make sure no candidate interview is likely to be in progress during the window.

---

## Part B – In the window

Set variables (bash, on a machine with `az` logged in):

```bash
RG=AZURE_GROUP
VM=meritlense-ui-server
OSDISK=meritlense-ui-server_OsDisk_1_cbabf8e6e1844eb384e85a59fb071ad6
STAMP=$(date -u +%Y%m%d-%H%M)
```

### B1. Record the current state

```bash
az vm show -g $RG -n $VM --query "{size:hardwareProfile.vmSize,ctrl:storageProfile.diskControllerType,sec:securityProfile.securityType}" -o table
az disk show -g $RG -n $OSDISK --query "{sku:sku.name,tier:tier,size:diskSizeGB}" -o table
```

Expected:
- VM: `Standard_D2als_v7` / `NVMe` / `TrustedLaunch`
- disk: `Premium_LRS` / `P4` / `30`

### B2. Database and media backup (on the VM)

```bash
cd /home/azureuser/meritlense
set -a; . ./.env; set +a
export PGPASSWORD="$DB_PASSWORD" PGHOST="$DB_HOST" PGPORT="${DB_PORT:-5432}" PGUSER="$DB_USER"
mkdir -p ~/backups; STAMP=$(date +%Y%m%d-%H%M)
pg_dump -Fc -f ~/backups/meritlense-A9-$STAMP.dump "$DB_NAME"
sha256sum ~/backups/meritlense-A9-$STAMP.dump > ~/backups/meritlense-A9-$STAMP.dump.sha256
pg_restore --list ~/backups/meritlense-A9-$STAMP.dump | grep -c "TABLE DATA"   # must be > 0
```

Then send a copy off the VM with the existing nightly script:

```bash
sudo bash /home/azureuser/meritlense/scripts/backup_offsite.sh
```

It must end with `Backup … completed successfully.`

The local dump sits on the disk being changed, so the off-VM copy is the one that counts.

### B3. Snapshot the OS disk

```bash
az snapshot create -g $RG -n a9-osdisk-pre-resize-$STAMP \
  --source $OSDISK --incremental true --sku Standard_LRS
az snapshot show -g $RG -n a9-osdisk-pre-resize-$STAMP --query provisioningState -o tsv   # Succeeded
```

**Don't continue until B2 and B3 both pass.**

### B4. Stop the VM (downtime starts)

```bash
az vm deallocate -g $RG -n $VM
az vm get-instance-view -g $RG -n $VM --query "instanceView.statuses[1].displayStatus" -o tsv   # VM deallocated
```

### B5. Resize the VM and switch the disk controller to SCSI

```bash
az vm update -g $RG -n $VM --size Standard_B2als_v2 --disk-controller-type SCSI
```

If this fails with a quota error, go back to A1. If it fails for any other reason, start the VM again unchanged (`az vm start`). Nothing has been altered yet, so this is a no-change rollback.

### B6. Change the OS disk to Standard SSD

```bash
az disk update -g $RG -n $OSDISK --sku StandardSSD_LRS
az disk show -g $RG -n $OSDISK --query "{sku:sku.name,tier:tier}" -o table   # StandardSSD_LRS / E4
```

### B7. Start the VM

```bash
az vm start -g $RG -n $VM
az vm show -g $RG -n $VM --query "{size:hardwareProfile.vmSize,ctrl:storageProfile.diskControllerType}" -o table
```

Expected: `Standard_B2als_v2` / `SCSI`.

If SSH doesn't come back within about 5 minutes, check the boot log:

```bash
az vm boot-diagnostics get-boot-log -g $RG -n $VM | tail -50
```

If it shows a mount or fstab failure, go to **Rollback R1**.

### B8. Check the server (on the VM)

```bash
lsblk                                   # root disk now shows as sda, not nvme0n1
free -m                                 # ~4 GB total
systemctl --failed                      # must list 0 units
systemctl is-active nginx gunicorn postgresql redis-server
sudo journalctl -u gunicorn -n 30 --no-pager
```

Every service must report `active`. If `redis-server` or `postgresql` has a different unit name on this VM, check those units instead.

### B9. Live site checks (downtime ends when these pass)

- [ ] `https://api.meritlense.com/` responds (not 502/504).
- [ ] `https://meritlense.com` loads, in both EN and AR.
- [ ] Log in as a test business account → the dashboard loads.
- [ ] Open an existing assessment report and its certificate.
- [ ] Start a test interview, and check that the read-aloud (TTS) plays and a question translates.
- [ ] The billing / plans page loads. No real payment is needed.
- [ ] Trigger one email (for example a password reset to a test inbox) and check it arrives branded.

If any check fails and can't be fixed within 15 minutes, go to **Rollback R1**.

### B10. Static Web App to the Free tier (no downtime)

Do this only after B9 passes, so the two changes are never being investigated at the same time.

```bash
az staticwebapp update -n meritlense-ui -g meritlense-ui_group --sku Free
az staticwebapp show -n meritlense-ui -g meritlense-ui_group --query "{sku:sku.name,domains:customDomains}" -o json
```

Expected: `Free` with both domains listed. Reload `https://meritlense.com` and `https://www.meritlense.com`. If either domain fails, go to **Rollback R2**.

### B11. Delete the unused private DNS zone

No Postgres server exists any more, and the database runs on the VM. Remove the VNet links first, then the zone:

```bash
ZONE=privatelink.postgres.database.azure.com
az network private-dns link vnet list -g azure_group -z $ZONE --query "[].name" -o tsv
# for each name printed:
az network private-dns link vnet delete -g azure_group -z $ZONE -n <link-name> --yes
az network private-dns zone delete -g azure_group -n $ZONE --yes
```

After deleting it, repeat the B9 login check once. The app talks to Postgres locally, so nothing should change.

---

## Rollback

### R1. VM back to the original size (use this if B5–B9 fail)

```bash
az vm deallocate -g $RG -n $VM
az disk update -g $RG -n $OSDISK --sku Premium_LRS
az vm update -g $RG -n $VM --size Standard_D2als_v7 --disk-controller-type NVMe
az vm start -g $RG -n $VM
```

Then repeat B8 and B9.

**If the disk itself is damaged**, restore it from the B3 snapshot:

```bash
az disk create -g $RG -n ${OSDISK}-restored --source a9-osdisk-pre-resize-$STAMP \
  --sku Premium_LRS --zone 2 --hyper-v-generation V2 --security-type TrustedLaunch
az vm deallocate -g $RG -n $VM
az vm update -g $RG -n $VM --os-disk ${OSDISK}-restored
az vm update -g $RG -n $VM --size Standard_D2als_v7 --disk-controller-type NVMe
az vm start -g $RG -n $VM
```

If database data is missing after that, restore the B2 dump: download it from the `backups` container in storage account `meritlense` and run `pg_restore`.

### R2. Static Web App back to Standard

```bash
az staticwebapp update -n meritlense-ui -g meritlense-ui_group --sku Standard
```

### R3. DNS zone

It isn't used, so it needs no rollback. If ever needed, recreate it with `az network private-dns zone create`.

---

## Part C – After the window

1. **Same night:** send the manager a short confirmation saying:
   - what changed
   - how long the downtime was
   - that the B9 checks passed
2. **For 7 days:** watch the VM's **CPU Credits Remaining** metric (portal → VM → Metrics). B-series VMs throttle when credits run out. With average CPU around 1%, credits should keep building up. If they trend toward 0, tell the manager. The fix would be B2as_v2 or going back to D2als_v7.
3. **Day 7:** if everything is stable, delete the snapshot so it stops costing money:

   ```bash
   az snapshot delete -g AZURE_GROUP -n a9-osdisk-pre-resize-<STAMP>
   ```

   The off-VM database backups stay, on their own 30-day retention.
4. **Cost report:**
   - **About 1 week after:** the first daily-cost figure from Cost Management, compared with the old ~$2.50/day.
   - **After the first full billing month:** the confirmed monthly total. Expected: ~$35 (~$44 if the Static Web App stays on Standard).
5. Update the execution register (A9 → Done, with evidence) and docs/MERITLENSE_PLATFORM_GUIDE.md §10.

---

## Log

| Step | Time (UTC) | Result | By |
|---|---|---|---|
| A1 quota ≥ 2 | | | |
| A2 fstab OK | | | |
| A3 SWA size < 250 MB | | | |
| B1 state recorded | | | |
| B2 dump + off-VM backup | | | |
| B3 snapshot Succeeded | | | |
| B4 deallocated (downtime start) | | | |
| B5 resized + SCSI | | | |
| B6 disk E4 | | | |
| B7 started | | | |
| B8 services active | | | |
| B9 site checks (downtime end) | | | |
| B10 SWA Free | | | |
| B11 DNS zone deleted | | | |
| C3 snapshot deleted | | | |
