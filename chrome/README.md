# Connect a Mixamo tab to the local service

The Chrome extension lets a local REST or MCP job use the official Mixamo editor to upload a character, place rigging markers, and download an FBX. Install it in the Chrome profile where you sign in to Adobe. Local stickman generation, catalog searches, and direct token-based exports work independently of the extension.

## Pair a tab

1. From the repository checkout, start `.venv/bin/mixamo-local serve` and keep the terminal open. The default REST port is `8765`.
2. In Chrome 120 or newer, open `chrome://extensions`, enable **Developer mode**, choose **Load unpacked**, and select the `chrome` directory containing `manifest.json`.
3. Open Mixamo in that Chrome profile, sign in, and load the English character editor. If the tab was open during installation, reload it so Chrome loads the content script. [Mixamo](https://www.mixamo.com/)
4. Copy the **local service key** using the command below. Open **Mixamo Local Bridge** from Chrome’s extensions menu, paste it into **Local API key**, check the REST port, and select **Connect this Mixamo tab**. Adobe authentication stays in the Mixamo editor. The extension keeps the local key and tab binding in Chrome session storage.

   ```sh
   pbcopy < "$(.venv/bin/mixamo-local key-path)"
   ```

5. Run `.venv/bin/mixamo-local status` in a second terminal or call `get_session_status` in your MCP client. Check `chrome.connected`. Keep the tab open while it processes a job.

## Upload and prepare a character

1. Submit an upload using `upload_character` with a relative file in the MCP input directory, or upload a multipart file to `POST /v1/characters/upload`. Save the returned `job_id` and `character_id`. [REST and MCP usage](../README.md#rest-api)
2. Mixamo has one active character per account. Before replacing a different active character, the extension downloads its neutral rig with mesh. The worker opens the backup in Blender and retains it under `chrome-bridge/backups` in the configured data directory. If validation fails, the job stops before the upload.
3. The extension submits the job’s model with a unique filename. Mixamo can map an existing humanoid FBX skeleton automatically. For `needs_markers`, orient the model, place the requested joints in the editor, and confirm the result. If the editor shows an internal model name from an archive, inspect the new model and use **Confirm uploaded model** in the extension after verifying its identity. [Adobe’s rigging guide](https://helpx.adobe.com/creative-cloud/help/mixamo-rigging-animation.html)
4. Follow `get_job` or `GET /v1/jobs/{id}`. A completed preparation makes the local character ready for subsequent exports. Use the local `character_id` to choose a motion or save its neutral rig.

## Download and recover

| Job or browser state | What to do |
| --- | --- |
| Waiting for the requested animation | Keep the editor open. If several clips have the same name, select the exact clip referenced in the job message. The extension checks its ID and the current character before exporting. |
| Chrome displays **Save As** | Finish the download. Chrome normally stores the expected FBX in `~/Downloads/mixamo-local/`. If the popup asks for the FBX, select the file just downloaded for that step. Verify whether the step requested the old character’s backup or the new character’s export. |
| The job waits after a browser restart | Reopen the English Mixamo editor, reconnect it to the local service, and check the job. The service persists the current phase. |
| Chrome closed after a download was requested | Inspect Chrome’s Downloads for a completed or in-progress file. If the intended download never started, complete it in the editor and supply its FBX with the popup picker. Blender validates the file before it is accepted. |
| The model changed while a job was active | Restore the requested model or follow the job’s instructions to confirm the intended character. The bridge checks the visible identity before changing or exporting it. |
| You need to stop | Cancel the queued or paused job through the API, then close any associated editor dialog. Use **Disconnect tab** to detach the tab. |

The extension uses permissions for the local loopback service and `www.mixamo.com`. Chrome’s navigation and download events help it match an output to the active job. It reads the editor’s visible controls and character or motion IDs and leaves signed download URLs in the browser. Developer-mode installation preserves the pinned extension ID `fafmlfejceojegdinibcflalpnbakfgc` used by the local service.
