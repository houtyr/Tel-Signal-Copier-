# Running the copier on a Windows VPS

The copier runs 24/7 on a rented Windows server instead of your PC. You open the dashboard from any browser,
behind a password and HTTPS. It's a Windows server because MT5 only runs on Windows.

> **Run the copier in one place only.** If the VPS and your PC both run it, every signal is copied twice.
> Stop it on your PC before you start it on the VPS.

## 1. Rent the server
- **OS:** Windows Server 2022, with 2 vCPU and 4 GB RAM. That's enough for a few MT5 terminals plus the copier.
- **Location:** near your brokers. For CME futures (Tradovate / ProjectX), that's Chicago or New York.
- **Providers:** Vultr, Contabo and AWS Lightsail all work. Expect about $20–40 a month including the Windows licence.
- You get an IP address and an Administrator password. Connect with **Remote Desktop**.

## 2. Install
On the server, through Remote Desktop:
1. Install **Python 3.13** from python.org and tick **Add python.exe to PATH**.
2. Install **Git for Windows**, then run:
   `git clone <your GitHub repo URL> C:\copier`
3. If you use MT5, install one terminal per MT5 account. Log in to each one and turn on **Algo Trading**.
4. Double-click `C:\copier\Downloads\signal_copier_app\telegram_prop_copier\start.bat` once. That sets up the
   Python environment. Then close the window.

## 3. Move your setup from the PC
1. Stop the copier on your PC.
2. Copy these files from the PC's app folder into the same folder on the server:
   - `settings.json`
   - `state.json`
   - `copier.db`
   - `copier.session`
   - the `paper_state\` folder

   With `copier.session` copied, you don't have to log in to Telegram again. Telegram may still send a "new login" notice.
3. Check MT5 terminal paths in each account's settings. They're probably different on the server.

## 4. Set the dashboard password
In the app folder on the server:
```
.venv\Scripts\python app.py --set-password
```
Use 12 or more characters. Until a password is set, the app refuses to accept connections from other machines.

## 5. HTTPS with Caddy (recommended)
Caddy gets a free HTTPS certificate and passes requests to the copier, which keeps listening only inside the server.
1. Point a domain or subdomain at the server's IP. For example, an `A` record for `copier.yourdomain.com`.
2. Download `caddy.exe` from caddyserver.com and put it in `C:\caddy`.
3. Create `C:\caddy\Caddyfile` containing:
   ```
   copier.yourdomain.com {
       reverse_proxy 127.0.0.1:8765
   }
   ```
4. Run `C:\caddy\caddy.exe run --config C:\caddy\Caddyfile` (step 6 makes it start automatically).
5. In Windows Firewall, allow inbound TCP **80 and 443** only. Don't open 8765.

Open `https://copier.yourdomain.com`. You'll see the login page.

**No domain?** Instead, run `start.bat --host 0.0.0.0 --no-browser` and open port 8765 in the firewall to your
own IP address only. Traffic isn't encrypted this way, so use it for testing only.

## 6. Start automatically after a reboot
MT5 needs a logged-in Windows desktop, so the copier starts at logon:
1. Use Sysinternals **Autologon** to sign Windows in automatically after a reboot.
2. Press Win+R, type `shell:startup` and press Enter.
3. In the folder that opens, create two shortcuts:
   - `start.bat --no-browser`, with "Start in" set to the app folder;
   - `C:\caddy\caddy.exe run --config C:\caddy\Caddyfile`.
4. Reboot once and check that the dashboard comes back by itself.

## 7. Updating
1. Close the copier window.
2. Run `git pull` in `C:\copier`.
3. Start it again with the shortcut. Your settings and trades are kept, because those files aren't in git.

## Security notes
- `settings.json` holds your broker passwords and API keys. Any value can be written as `${VAR_NAME}` to read it
  from a Windows environment variable instead.
- Remote Desktop: use a long Administrator password. If your provider has a firewall, allow RDP only from your own IP.
- **Log out** with the ⏻ button. Sessions last 30 days. Running `--set-password` again signs everyone out.
