# Admissions: per-course details on a lead

## What it does

- **Admissions tab on every lead.** One box per course on the lead, with the 12 Deal Won
  fields: training start date, mode of training, batch type, course duration, class timing,
  date of enrollment, schedule finalized?, trainer profile shared?, certificates promised,
  training cost, exam voucher cost and exam kit cost. Dates use a calendar and choices
  use dropdowns.
- **Popup after saving products.** When an agent saves new courses on a lead, a popup
  opens in that agent's browser, a few seconds after the save, for the courses that have
  no details yet. Courses already filled are not asked again. "Fill later" closes it.
  - If no Bitrix tab of that agent is open, they get a Bitrix notification with a link
    instead.
- **Deal Won waits.**
  - The payment still goes through as before: payment, invoice, receipt and the
    Payment Received stage.
  - The step that moves the lead to Deal Won waits until every course has its details.
    The agent is told.
  - Their last save in the tab lets it continue on its own, with the real values written
    into the lead's Deal Won fields instead of placeholders.
- **B2C Ops cards.** When the per-course split is on, each course's Ops card gets that
  course's details.

## Bought courses in the form (`ADMISSIONS_BOUGHT_COURSES=true`)

Off by default. When on:

- The lead's **Products** are what the customer enquired about. The app does not change them.
- The form holds what they **bought**: "+ Add course" searches the active catalog, and each
  course gets an amount (tax included) with VAT 5% or No tax. Their sum is written to the
  lead's Total Amount and Amount (on every change), and the instalments must add up to it.
- Courses and amounts can change until the first payment. Details can be edited at any stage;
  later edits are copied to that course's lead, Sales card and Ops card (not to Finance).
- The popup at Generate Payment Link also opens when no course is added, and the link waits.
- After payment:
  - Enquired course bought too: the lead keeps it, every other bought course gets a new lead.
  - Enquired course not bought: every bought course gets a new lead, and the enquiry lead is
    moved to Deal Lost with a note. Its amounts are not split.
  - A lead with no Products keeps the first bought course.
- Each new lead's **Hawkeye** field (`UF_CRM_HAWKEYE`) shows its own course: "Hawkeye" or
  "Non Hawkeye", read from the course's Hawkeye property in the catalog. The parent's value is
  not copied. If the catalog has no value for the course, the copied one stays.
- One lead per order gets **Source Cross Sell = Yes** (`UF_CRM_1796726707306`).
- Sales, Ops and Finance cards show the bought courses.
- Leads already paid keep working from their Products, as before.
- Deal cards get a **Courses & Payments** tab: each course with its share, what is collected and
  what is left, the payments and the instalment plan. Press **Install / update** in the app once
  to add it. It only reads, and only for people who can open the card.
- Optional: `BITRIX_LEAD_LOST_TRIGGER_CODE` = the code of the "Track inbound webhook" trigger on
  the Deal Lost stage. Without it the app sets the stage itself.

Needed before switching it on:

1. The **cross-sell split** switched on in Settings (the link waits otherwise).
2. A **deal** field "Source Cross Sell" that Bitrix fills from the lead at conversion, and the
   Finance copy rule: *Source is not Cross Sell* **OR** *Source Cross Sell = Yes*. Without it,
   an order whose enquired course was not bought gets no Finance card.
3. The Sales pipeline's outbound webhook (it also writes the bought courses on the cards).
4. One test order of each kind on the real portal.

## Who does what to switch it on

Do steps 1 to 6 off-hours, with Sabith present. Nothing changes in Bitrix until step 3.

1. **Deploy** this branch. The feature is off (`ADMISSIONS_ENABLED=false`).
2. **Create the local app** in Bitrix (admin): *Developer resources → Other → Local
   application*.
   - Server-side app, no UI-only.
   - Handler path: `https://<backend>/b24/app`
   - Initial installation path: `https://<backend>/b24/install`
   - Permissions: `crm`, `placement`, `user`. Notifications go through the backend's
     existing webhook, so the app does not need `im`.
   - Save, then copy the **client_id** (application code).
   - Do not paste the client secret anywhere; this app does not need it.
3. **Railway variables** (backend):
   - `ADMISSIONS_ENABLED=true`
   - `B24_APP_CLIENT_ID=<client_id>`

   Redeploy.
4. **Install** (admin): open the app in Bitrix. The install page opens.
   - Type the pilot users' Bitrix IDs and press **Install / update**.
   - It adds the *Admissions* tab, listens for lead saves, and loads the popup frame for
     those users only.
5. **Give access**: in the app's settings, allow the pilot agents to use it. The tab only
   shows to people with access.
6. **Pilot switch**: in the staff app, go to *Settings → Admission details (Bitrix)*.
   - Put the same user IDs in the pilot list.
   - The popup switch there turns the popup off for everyone at once, without touching
     Bitrix.

### Optional, each needs a yes first

- **Block Deal Won inside Bitrix too** (for leads moved by hand):
  1. Run `python backend/scripts/create_admission_status_field.py --create`.
  2. Make *Admission details* "Required at stage → Deal Won" in the lead form settings.
  3. Set `BITRIX_FIELD_ADMISSION_STATUS=UF_CRM_ADMISSION_STATUS`.
- **One Ops card per course**:
  1. Set `BITRIX_B2C_PIPELINE_ID=42`.
  2. **At the same moment** turn off the Bitrix robot that copies the Sales deal to
     B2C Operations. If both run, every sale gets duplicate Ops cards.

## Checks on a test lead before the pilot

| Check | Expected |
|---|---|
| Add two courses, save | Popup within a few seconds, two boxes, right names |
| Fill both, save | Tab shows both "Complete" |
| Add a third course, save | Popup shows only the third |
| Close the popup | Tab shows the course as missing |
| Save the lead without touching products | No popup |
| Another user has the lead open | Only the person who saved gets the popup |
| A web-form lead arrives with a product | No popup |
| Pay a lead with a course missing details | Stays at Payment Received; agent told; finishing the details moves it on |
| Settings → popup off | No popup for anyone; tab still works |

## Things to watch

- **Hidden frame.** Bitrix removes the hidden popup frame if its page is slow more than
  10 times a day. The page is static and does no work, but if it happens the backend
  log says "Bitrix removed the hidden popup frame". Press **Install / update** again.
- **Who saved.** Integrations that write to the lead are never prompted (users 1, 31,
  118620; `ADMISSIONS_SKIP_USER_IDS`).
  - If Bitrix does not say who saved, the app reads the lead once per save to find out.
- **Browser not connected.** If a lead reaches Generate Payment Link while the agent's
  Bitrix tab is not connected (page reload, deploy), the popup is kept for 5 minutes and
  opens when the tab connects, only if the lead is still in that stage and details are
  still missing. A backend restart forgets it.
- **Removed courses.** A course taken off the lead keeps its details. They are listed at
  the bottom of the tab.
- **Mobile.** The Bitrix mobile app is not supported in this version. The tab may show,
  but the popup does not.
