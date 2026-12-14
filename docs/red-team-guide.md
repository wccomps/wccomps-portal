# Red Team Submission Guide

How to submit and manage your findings in the WCComps scoring portal.

## Submitting a Finding

Navigate to `/scoring/red-team/` and fill out the form.

### 1. Attack Details

- **Attack Type** — pick from the dropdown (e.g., RCE, SQL Injection, Brute Force)
- **Source IP** — either enter a single IP address, or select one of your IP pools if you're rotating through multiple addresses

### 2. Target Information

- **Affected Boxes** — click the buttons for the systems you compromised. Target IPs and available services auto-populate based on your selection.
- **Affected Service** — which service on the box was exploited (dropdown filters based on selected boxes)

### 3. Attack Characteristics

- **Universally attempted** — check this if you tried the attack against all teams
- **Persistence established** — check this if you maintained persistent access

### 4. Attack Outcomes

Choose the highest access level you obtained (one choice):

| Access level | Deduction |
|---|---|
| No access | 0 |
| User access | -25 |
| Root access | -100 |

Then check every other outcome that applies. Each adds to the deduction per affected team. Privilege
escalation pairs with user access: you got in as a user, then escalated.

| Outcome | Deduction |
|---|---|
| Privilege escalation | -100 |
| Credentials recovered | -50 |
| Sensitive files recovered | -25 |
| Credit cards recovered | -50 |
| PII recovered | -200 |
| Encrypted DB recovered | -25 |
| DB decrypted | -25 |

The total deduction per team updates in real time as you choose the access level and check outcomes.

### 5. Affected Teams

Click team number buttons to select which teams were compromised. "Select All" and "Deselect All" buttons are available.

### 6. Evidence

Upload screenshots, logs, or other proof: up to 20 files, max 10MB each (50MB total).

### 7. Notes

Free text for additional context about the attack.

## Viewing Your Findings

| Page | URL |
|---|---|
| Findings | `/scoring/red/` |
| Single finding | `/scoring/red-team/score/<id>/` |

The findings list opens on **All** for Red Team and **Pending Only** for Gold Team (including users with both
roles). Filter by status, target team, attack type or submitter, or search the findings.

On a finding's detail page, **Affected Boxes** uses the same inventory labels as the picker
(for example, `.12 TREX`). If the inventory has no match or lists conflicting labels, the recorded name is shown.

You can **delete** your own findings as long as they haven't been approved yet.

## IP Pool Management

If you're rotating through multiple source IPs, you can save them as reusable pools instead of entering a single IP each time.

| Action | URL |
|---|---|
| View your pools | `/scoring/red-team/ip-pools/` |
| Create a pool | `/scoring/red-team/ip-pools/create/` |
| Edit a pool | `/scoring/red-team/ip-pools/<id>/edit/` |
| Delete a pool | `/scoring/red-team/ip-pools/<id>/delete/` |

You can also create a new pool on the fly from the submission form using the "Create Pool" button.

## What Happens After You Submit

1. Your finding is created
2. Gold Team reviews the finding
3. Once approved, the point deductions are applied to the affected teams' scores

## API / Scripted Submissions

There is no dedicated REST API for submitting findings. Submission is form-based and requires browser authentication with CSRF tokens.
