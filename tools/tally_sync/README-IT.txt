BBPL Tally Sync - setup on the Tally server
==========================================

What it does
  A small PowerShell program runs under its own Windows user on the Tally server. Every few seconds it asks
  the ERP (https://erpbbpl.com) for entries, posts them to TallyPrime on the same computer, and sends Tally's
  answer back. The program itself only connects OUT to the ERP over HTTPS. TallyPrime's own port must be
  closed to every other computer (step 5).

What is needed (once)
  1. A Windows user for the sync, for example "tallysync". Its session must stay logged on
     (no automatic log-off after 1 hour for this user).
  2. TallyPrime for that user, from its own Tally folder, with the companies to be filled open,
     and in F1 > Settings > Connectivity: "TallyPrime acts as" = Server, its own port (for example 9010).
     A Tally licence seat while it is open.
  3. HTTPS out to https://erpbbpl.com allowed for that user.
  4. The API key and secret of the ERP user for the program (given by Trustbit, typed in once, never sent by mail).
  5. Windows Firewall: block the Tally port from every other computer, for example (as administrator):
       New-NetFirewallRule -DisplayName "Tally sync port closed" -Direction Inbound -Protocol TCP -LocalPort 9010 -Action Block
     Only the sync user and the administrators should log on to the server where this Tally runs.
  6. The server must never sleep or hibernate, and the sync user must not be logged off (a locked screen
     is fine). Sleep stops the program without any message. For example (as administrator):
       powercfg /change standby-timeout-ac 0
       powercfg /change hibernate-timeout-ac 0
     If the program is silent for more than 5 minutes (08:00-20:00) or 30 minutes (night), or TallyPrime is closed, the ERP shows it in red on Tally Sync Entries.
  7. On the ERP side (done by Trustbit): a key used only for this server, and this server's public
     address entered in the sync settings' allowed address list.

Install (logged on as the sync user)
  powershell -ExecutionPolicy Bypass -File BBPL-TallySync.ps1 -Install -Erp https://erpbbpl.com -Companies "Exact Tally company name" -Port 9010
    - several companies: -Companies "Company one;Company two"
    - the program writes ONLY into the companies listed here
    - it starts at once and at every log-on of this Windows user, from its own copy in %LOCALAPPDATA%\BBPL-TallySync
    - it has no window and nothing in the taskbar. Windows Task Scheduler starts it through wscript.exe (Windows
      Script Host) and looks every minute: if it is not running, it is started again. If security software
      blocks it, allow only the two files BBPL-TallySync.vbs and BBPL-TallySync.ps1 in that folder.
    - installing again on the same ERP address: press only Enter at the key question to keep the saved key

Check
  powershell -ExecutionPolicy Bypass -File BBPL-TallySync.ps1 -Test
    shows whether the ERP key works and whether Tally answers on the port. Changes nothing.

Other
  -Stop       stop the program; it stays off until -Start (ending it in Task Manager is not enough: it comes back)
  -Start      start it again
  -SetKey     type in a new key (for example after the key was changed in the ERP)
  -Uninstall  stop the program and remove its automatic start
  Settings, key and logs: %LOCALAPPDATA%\BBPL-TallySync  (key encrypted for this Windows user only;
  logs kept 30 days, they hold no entry contents)

When Tally is closed or the server restarts
  Nothing is lost. The entries wait in the ERP and go when Tally is open again.
  After a server restart: log on as the sync user and open TallyPrime with its companies (passwords if any).
