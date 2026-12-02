# Copyright (c) 2022, Shridhar Patil and contributors
# For license information, please see license.txt
import json
import frappe
from frappe import _, throw
from frappe.model.document import Document
from frappe.integrations.utils import make_post_request

from frappe_whatsapp.utils import get_whatsapp_account, format_number

# WhatsappIntegratedMarker — marks the Interakt-relay send adapter below.
# Everything under this marker translates the app's Meta-shaped payloads to
# Interakt's /v1/public/message/ contract (Template sends + session replies).
WHATSAPP_INTEGRATED_MARKER = "WhatsappIntegratedMarker"

class WhatsAppMessage(Document):
    def validate(self):
        self.set_whatsapp_account()

    def on_update(self):
        self.update_profile_name()

    def update_profile_name(self):
        number = self.get("from")
        if not number:
            return
        from_number = format_number(number)

        if (
            self.has_value_changed("profile_name")
            and self.profile_name
            and from_number
            and frappe.db.exists("WhatsApp Profiles", {"number": from_number})
        ):
            profile_id = frappe.get_value("WhatsApp Profiles", {"number": from_number}, "name")
            frappe.db.set_value("WhatsApp Profiles", profile_id, "profile_name", self.profile_name)

    def create_whatsapp_profile(self):
        number = format_number(self.get("from") or self.to)
        if not frappe.db.exists("WhatsApp Profiles", {"number": number}):
            frappe.get_doc({
                "doctype": "WhatsApp Profiles",
                "profile_name": self.profile_name,
                "number": number,
                "whatsapp_account": self.whatsapp_account
            }).insert(ignore_permissions=True)

    def set_whatsapp_account(self):
        """Set whatsapp account to default if missing"""
        if not self.whatsapp_account:
            account_type = 'outgoing' if self.type == 'Outgoing' else 'incoming'
            default_whatsapp_account = get_whatsapp_account(account_type=account_type)
            if not default_whatsapp_account:
                throw(_("Please set a default outgoing WhatsApp Account or Select available WhatsApp Account"))
            else:
                self.whatsapp_account = default_whatsapp_account.name

    """Send whats app messages."""
    def before_insert(self):
        """Send message."""
        self.set_whatsapp_account()
        # Route to template path when a template is selected,
        # since message_type is read_only and cannot be set from the UI.
        if self.template:
            self.message_type = "Template"
        self.send_outgoing()
        self.create_whatsapp_profile()

    def send_outgoing(self):
        """Dispatch an Outgoing message to Meta.

        Called from `before_insert` for first-time sends and from bulk
        retry for re-sending Failed messages. No-op for non-Outgoing docs.
        On non-template sends, raises and sets status to Failed on error;
        on template sends, `send_template` -> `notify` raises on error.
        """
        if self.type != "Outgoing":
            return

        if self.message_type != "Template":
            link = None
            if self.content_type in ("document", "image", "video", "audio"):
                link = self._interakt_media_url(self.attach)
                if not link:
                    frappe.throw(
                        _("Attach a media file to send a {0} message").format(self.content_type)
                    )

            data = {
                "messaging_product": "whatsapp",
                "to": format_number(self.to),
                "type": self.content_type,
            }
            if self.is_reply and self.reply_to_message_id:
                data["context"] = {"message_id": self.reply_to_message_id}
            if self.content_type in ["document", "image", "video"]:
                data[self.content_type.lower()] = {
                    "link": link,
                    "caption": self.message,
                }
            elif self.content_type == "reaction":
                data["reaction"] = {
                    "message_id": self.reply_to_message_id,
                    "emoji": self.message,
                }
            elif self.content_type == "text":
                data["text"] = {"preview_url": True, "body": self.message}

            elif self.content_type == "audio":
                data["audio"] = {"link": link}

            elif self.content_type == "interactive":
                # Interactive message (buttons or list)
                data["type"] = "interactive"
                buttons_data = json.loads(self.buttons) if isinstance(self.buttons, str) else self.buttons

                if isinstance(buttons_data, list) and len(buttons_data) > 3:
                    # Use list message for more than 3 options (max 10)
                    data["interactive"] = {
                        "type": "list",
                        "body": {"text": self.message},
                        "action": {
                            "button": "Select Option",
                            "sections": [{
                                "title": "Options",
                                "rows": [
                                    {"id": btn["id"], "title": btn["title"], "description": btn.get("description", "")}
                                    for btn in buttons_data[:10]
                                ]
                            }]
                        }
                    }
                else:
                    # Use button message for 3 or fewer options
                    data["interactive"] = {
                        "type": "button",
                        "body": {"text": self.message},
                        "action": {
                            "buttons": [
                                {
                                    "type": "reply",
                                    "reply": {"id": btn["id"], "title": btn["title"]}
                                }
                                for btn in buttons_data[:3]
                            ]
                        }
                    }

            elif self.content_type == "flow":
                # WhatsApp Flow message
                if not self.flow:
                    frappe.throw(_("WhatsApp Flow is required for flow content type"))

                flow_doc = frappe.get_doc("WhatsApp Flow", self.flow)

                if not flow_doc.flow_id:
                    frappe.throw(_("Flow must be created on WhatsApp before sending"))

                # Determine flow mode - draft flows can be tested with mode: "draft"
                flow_mode = None
                if flow_doc.status != "Published":
                    flow_mode = "draft"
                    frappe.msgprint(_("Sending flow in draft mode (for testing only)"), indicator="orange")

                # Get first screen if not specified
                flow_screen = self.flow_screen
                if not flow_screen and flow_doc.screens:
                    flow_screen = flow_doc.screens[0].screen_id

                data["type"] = "interactive"
                data["interactive"] = {
                    "type": "flow",
                    "body": {"text": self.message or "Please fill out the form"},
                    "action": {
                        "name": "flow",
                        "parameters": {
                            "flow_message_version": "3",
                            "flow_id": flow_doc.flow_id,
                            "flow_cta": self.flow_cta or flow_doc.flow_cta or "Open",
                            "flow_action": "navigate",
                            "flow_action_payload": {
                                "screen": flow_screen
                            }
                        }
                    }
                }

                # Add draft mode for testing unpublished flows
                if flow_mode:
                    data["interactive"]["action"]["parameters"]["mode"] = flow_mode

                # Add flow token - generate one if not provided (required by WhatsApp)
                flow_token = self.flow_token or frappe.generate_hash(length=16)
                data["interactive"]["action"]["parameters"]["flow_token"] = flow_token

            try:
                self.notify(data)
                self.status = "Success"
            except Exception as e:
                self.status = "Failed"
                frappe.throw(f"Failed to send message {str(e)}")
        elif not self.message_id:
            self.send_template()

    def send_template(self):
        """Send template."""
        template = frappe.get_doc("WhatsApp Templates", self.template)
        data = {
            "messaging_product": "whatsapp",
            "to": format_number(self.to),
            "type": "template",
            "template": {
                "name": template.actual_name or template.template_name,
                "language": {"code": template.language_code},
                "components": [],
            },
        }

        parameters = []
        template_parameters = []
        if template.sample_values:
            field_names = template.field_names.split(",") if template.field_names else template.sample_values.split(",")

            if self.body_param is not None:
                params = list(json.loads(self.body_param).values())
                for param in params:
                    parameters.append({"type": "text", "text": param})
                    template_parameters.append(param)
            elif self.flags.custom_ref_doc:
                custom_values = self.flags.custom_ref_doc
                for field_name in field_names:
                    value = custom_values.get(field_name.strip())
                    parameters.append({"type": "text", "text": value})
                    template_parameters.append(value)                    

            else:
                ref_doc = frappe.get_doc(self.reference_doctype, self.reference_name)
                for field_name in field_names:
                    value = ref_doc.get_formatted(field_name.strip())
                    parameters.append({"type": "text", "text": value})
                    template_parameters.append(value)

            self.template_parameters = json.dumps(template_parameters)

        # Always add the body component, even if parameters list is empty
        data["template"]["components"].append({
            "type": "body",
            "parameters": parameters,
        })

        if template.header_type in ("IMAGE", "VIDEO", "DOCUMENT"):
            media_url = self._interakt_media_url(self.attach or template.sample)
            if not media_url:
                frappe.throw(_(
                    "Template '{0}' has a {1} header but no media URL — set Attach on the "
                    "message or Sample on the template, as a public file."
                ).format(self.template, template.header_type))

            media_key = template.header_type.lower()
            header_param = {"type": media_key, media_key: {"link": media_url}}
            if template.header_type == 'DOCUMENT':
                header_param[media_key]["filename"] = "document.pdf"  # should be configurable
            data['template']['components'].append({
                "type": "header",
                "parameters": [header_param]
            })

        # We check this before standard buttons because MPM is an interactive action
        has_mpm = False
        if self.product_catalog_json:
            try:
                catalog_data = json.loads(self.product_catalog_json)
                data['template']['components'].append({
                    "type": "button",
                    "sub_type": "mpm",
                    "index": "0",
                    "parameters": [
                        {
                            "type": "action",
                            "action": catalog_data
                        }
                    ]
                })
                has_mpm = True
            except Exception as e:
                frappe.log_error(f"Failed to parse Product Catalog JSON: {str(e)}", "WhatsApp MPM Error")

        if template.buttons:
            # Only buttons with *runtime* parameters go into components.
            # Static Call Phone and static Visit Website buttons are applied
            # by Meta from the approved template — sending them here yields
            # "sub_type must be one of {...}" errors since Meta no longer
            # accepts `phone_number`. See issue #188.
            button_parameters = []
            for idx, btn in enumerate(template.buttons):
                # Shift index if MPM was added at index 0
                current_idx = str(idx + 1) if has_mpm else str(idx)

                if btn.button_type == "Quick Reply":
                    button_parameters.append({
                        "type": "button",
                        "sub_type": "quick_reply",
                        "index": current_idx,
                        "parameters": [{"type": "payload", "payload": btn.button_label}]
                    })
                elif btn.button_type == "Visit Website" and btn.url_type == "Dynamic":
                    ref_doc = frappe.get_doc(self.reference_doctype, self.reference_name)
                    url = ref_doc.get_formatted(btn.website_url)
                    button_parameters.append({
                        "type": "button",
                        "sub_type": "url",
                        "index": current_idx,
                        "parameters": [{"type": "text", "text": url}]
                    })

            if button_parameters:
                data['template']['components'].extend(button_parameters)

        self.notify(data)

    def notify(self, data):
        """Send via Interakt's public message API.

        Upstream builders still produce a Meta-shaped payload; this adapter
        translates it to Interakt's Template send contract and posts to
        `{account.url}/{account.version}/public/message/` — configure the
        WhatsApp Account with url=https://api.interakt.ai, version=v1 and
        the Interakt API key in `token` (sent as `Authorization: Basic`).
        Interakt's public API only supports template sends.
        """
        whatsapp_account = frappe.get_doc(
            "WhatsApp Account",
            self.whatsapp_account,
        )
        token = whatsapp_account.get_password("token")

        headers = {
            "authorization": f"Basic {token}",
            "content-type": "application/json",
        }
        try:
            response = make_post_request(
                f"{whatsapp_account.url}/{whatsapp_account.version}/public/message/",
                headers=headers,
                data=json.dumps(self._interakt_payload(data)),
            )
            self.message_id = response.get("id") or response.get("message_id")

        except Exception as e:
            # integration_request is only set when the HTTP call actually ran;
            # errors raised in _interakt_payload (e.g. non-template reject) have
            # no response to parse — surface the original error instead.
            res = {}
            ir = getattr(frappe.flags, "integration_request", None)
            if ir is not None:
                try:
                    res = ir.json().get("error", {}) or {}
                except Exception:
                    pass
            error_message = res.get("Error", res.get("message")) or str(e)
            frappe.get_doc(
                {
                    "doctype": "WhatsApp Notification Log",
                    "template": "Text Message",
                    "meta_data": ir.json() if ir is not None else str(e),
                }
            ).insert(ignore_permissions=True)

            frappe.throw(msg=error_message, title=res.get("error_user_title", "Error"))

    def _interakt_media_url(self, path):
        """Resolve an attach/sample path into a public URL Interakt can fetch.

        Interakt's servers download the media themselves — the URL must be
        reachable without auth. /private/files/ paths are copied to a public
        File doc (the original stays private) so sends don't die on an
        opaque downstream 400. Also normalizes the join so we never emit
        `site.com//files/x.png`.
        """
        if not path:
            return None
        if path.startswith("http"):
            return path
        if path.lstrip("/").startswith("private/files/"):
            path = self._interakt_public_copy(path)
        return f"{frappe.utils.get_url().rstrip('/')}/{path.lstrip('/')}"

    def _interakt_public_copy(self, path):
        """Copy a private file to a public File doc and return its file_url.

        Reuses the public copy when one already exists at the same name so
        retries don't pile up duplicate File rows.
        """
        file_doc = frappe.get_doc("File", {"file_url": path})
        public_url = "/files/" + file_doc.file_name
        if frappe.db.exists("File", {"file_url": public_url}):
            return public_url
        new_file = frappe.get_doc({
            "doctype": "File",
            "file_name": file_doc.file_name,
            "content": file_doc.get_content(),
            "is_private": 0,
        }).insert(ignore_permissions=True)
        return new_file.file_url

    def _interakt_payload(self, data):
        """Translate the Meta-shaped payload built upstream into Interakt's
        `/v1/public/message/` contract.

        `callbackData` carries this doc's name so delivery/read webhooks
        can correlate back even before Interakt's message id is known.
        Phone split assumes a 10-digit national number (country code is
        whatever precedes it — pass full international digits in `to`).
        """
        to = data.get("to", "")
        if data.get("type") != "template":
            return self._interakt_session_payload(to, data)

        template = data["template"]
        body = {
            "name": template["name"],
            "languageCode": template["language"]["code"],
        }
        for component in template.get("components") or []:
            parameters = component.get("parameters") or []
            if component.get("type") == "body":
                body["bodyValues"] = [p.get("text", "") for p in parameters]
            elif component.get("type") == "header":
                for p in parameters:
                    link = (
                        p.get("image") or p.get("video") or p.get("document") or {}
                    ).get("link")
                    if link:
                        body["headerValues"] = [link]
                        if p.get("document"):
                            body["fileName"] = p["document"].get("filename") or "document.pdf"
            elif component.get("type") == "button":
                index = component.get("index", "0")
                sub_type = component.get("sub_type")
                values = [p.get("text") or p.get("payload") or "" for p in parameters]
                if sub_type == "url":
                    # Dynamic-URL CTA buttons take values; nothing else does.
                    body.setdefault("buttonValues", {})[index] = values
                elif sub_type == "quick_reply":
                    # Quick-reply payloads go in buttonPayload (Haptik bot flows),
                    # never buttonValues.
                    body.setdefault("buttonPayload", {})[index] = values
                # mpm and other sub_types have no Interakt equivalent — drop.

        return {
            "countryCode": f"+{to[:-10]}" if len(to) > 10 else "+91",
            "phoneNumber": to[-10:],
            "type": "Template",
            "callbackData": self.name,
            "template": body,
        }

    def _interakt_session_payload(self, to, data):
        """WhatsappIntegratedMarker — free-form session reply.

        Interakt accepts Text/Image/Document/Audio/Video on the same
        endpoint, but only inside Meta's 24-hour customer-service window
        (the customer must have messaged within the last 24h — otherwise
        Interakt rejects the send). Interactive lists/buttons, reactions
        and flows have no Interakt session equivalent.
        """
        content_type = data.get("type")
        payload = {
            "fullPhoneNumber": f"+{to}" if len(to) > 10 else f"+91{to}",
            "callbackData": self.name,
        }
        if content_type == "text":
            payload["type"] = "Text"
            payload["data"] = {"message": data["text"]["body"]}
        elif content_type in ("image", "video", "document", "audio"):
            media = data.get(content_type) or {}
            payload["type"] = content_type.capitalize()
            payload["data"] = {
                "mediaUrl": media.get("link"),
                "message": media.get("caption") or "",
            }
            if content_type == "document":
                payload["data"]["fileName"] = media.get("filename") or "document.pdf"
        else:
            frappe.throw(_(
                "Interakt relay does not support '{0}' session messages — "
                "send a template instead"
            ).format(content_type))
        return payload

    def format_number(self, number):
        """Format number."""
        if number.startswith("+"):
            number = number[1 : len(number)]

        return number

    @frappe.whitelist()
    def send_read_receipt(self):
        """Interakt's public API has no read-receipt endpoint — no-op."""
        return


def on_doctype_update():
    frappe.db.add_index("WhatsApp Message", ["reference_doctype", "reference_name"])


@frappe.whitelist()
def send_template(to, reference_doctype, reference_name, template):
    try:
        doc = frappe.get_doc({
            "doctype": "WhatsApp Message",
            "to": to,
            "type": "Outgoing",
            "message_type": "Template",
            "reference_doctype": reference_doctype,
            "reference_name": reference_name,
            "content_type": "text",
            "template": template
        })

        doc.save()
    except Exception as e:
        raise e
