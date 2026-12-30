# Private BBB recordings, watched from Odoo without a BBB login

Recordings stay private on the BigBlueButton server. When an allowed person
clicks **Watch** in Odoo, Odoo gives them a **signed link that works for 3 hours**.
The allowed people are coordinators with the "View Lesson Recordings" permission,
admins, and the tutors a recording is shared with.
The BBB server (nginx) checks the signature, then opens that one recording.
Nobody needs a BBB or Greenlight login, and video streams straight from BBB.

The Odoo side works without this setup. Until a secret is set in Odoo, Watch
uses BBB's plain recording link, as before.

## How it works

1. Odoo checks permission, then sends the browser to
   `https://<bbb>/odoo-recording/<recordID>?md5=<signature>&expires=<unix time>`.
2. nginx checks the signature with its standard `secure_link` module:
   - a wrong signature gets **403**;
   - a link more than 3 hours old gets **410**;
   - a valid link sets two cookies for that recording only
     (path `/presentation/<recordID>/`) and opens the BBB player.
3. The player loads the recording's content from `/presentation/<recordID>/...`.
   nginx serves those files only with a valid, unexpired cookie for that same
   recording. Anything else gets **403**.

## Setup on the BBB server

1. **Check the module is there:** `nginx -V 2>&1 | grep -o with-http_secure_link_module`
   should print `with-http_secure_link_module`.
2. **Find the current recording lock.** Today every `/playback/...` and
   `/presentation/...` request is redirected to `/gl` (Greenlight). Find the rule:

   ```sh
   grep -rn -e "/gl" -e "playback" -e "location /presentation" \
        /etc/nginx/sites-enabled /etc/bigbluebutton/nginx /usr/share/bigbluebutton/nginx
   ```

   - Remove only that redirect for `/playback` and `/presentation`.
   - Keep BBB's own player location (`location /playback/presentation/2.3 { ... }`)
     exactly as BBB ships it. The player is a JavaScript app with no lesson content.
   - If the redirect is an `auth_request` check against Greenlight, so that
     logged-in Greenlight users can still watch, share the grep output before
     changing anything. The snippet below would replace that check for
     `/presentation/<recordID>/`.
3. **Create a secret** (once): `openssl rand -hex 32`.
4. **Create `/etc/bigbluebutton/nginx/odoo-recordings.nginx`.** BBB includes
   `/etc/bigbluebutton/nginx/*.nginx` inside its server block. Run
   `chmod 640` on the file and `chown root:www-data` it, then replace
   `PUT-THE-SECRET-HERE` in **both** places:

   ```nginx
   # Odoo's signed Watch link: check it, set the viewing cookies for this one
   # recording, open the player.
   location ~ "^/odoo-recording/(?<rec_id>[0-9a-f]{40}-[0-9]{13})$" {
       secure_link $arg_md5,$arg_expires;
       secure_link_md5 "$secure_link_expires$rec_id PUT-THE-SECRET-HERE";
       if ($secure_link = "")  { return 403; }
       if ($secure_link = "0") { return 410; }
       add_header Set-Cookie "odoorec_md5=$arg_md5; Path=/presentation/$rec_id/; Secure; HttpOnly; SameSite=Lax" always;
       add_header Set-Cookie "odoorec_exp=$arg_expires; Path=/presentation/$rec_id/; Secure; HttpOnly; SameSite=Lax" always;
       add_header Cache-Control "no-store" always;
       return 302 /playback/presentation/2.3/$rec_id;
   }

   # The recording's content (slides, audio/video, chat): only with a valid
   # cookie for this same recording.
   location ~ "^/presentation/(?<rec_id>[0-9a-f]{40}-[0-9]{13})/" {
       secure_link $cookie_odoorec_md5,$cookie_odoorec_exp;
       secure_link_md5 "$secure_link_expires$rec_id PUT-THE-SECRET-HERE";
       if ($secure_link = "")  { return 403; }
       if ($secure_link = "0") { return 403; }
       root /var/bigbluebutton/published;
   }
   ```

   These are regex locations, so they take priority over BBB's plain
   `location /presentation`. Anything under `/presentation/` that isn't a
   recording ID still falls through to the server's other rules.
5. **Reload:** `nginx -t && systemctl reload nginx`.
6. **In Odoo:** Settings › Virtual Classroom › BigBlueButton › **Private Recording
   Links**. Paste the same secret and save.

## Check it

- Open a recording with Watch in a private browser window, with no Greenlight
  login. It should play, and seeking in the video should work.
- `curl -sI https://<bbb>/presentation/<recordID>/metadata.xml` with no cookie
  should return `403`.
- Opening the same Watch link more than 3 hours later should return `410`.
- A Watch link for recording A doesn't open recording B.
- The class page's Join Log in Odoo shows a "Watched recording" row for each Watch.

## Security notes

- A plain recording address, without the signed link or cookie, gets 403.
- A link opens one recording only, and stops working after 3 hours. The expiry
  is part of the signature, so it can't be changed or extended.
- **A leaked link can be used by anyone until it expires**, and it can't be
  cancelled early, except by changing the secret.
- The secret is the master key. Keep it admin-only in Odoo and root-only on the
  BBB server. Changing it in both places cancels every outstanding link and cookie.
- Links aren't tied to the viewer's IP address, so viewers on mobile data and
  school networks still work.
- Anyone allowed to watch can still download or screen-record while watching.
  No setup can prevent that.
