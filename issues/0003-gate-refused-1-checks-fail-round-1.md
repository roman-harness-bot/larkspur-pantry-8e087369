# #3 Gate refused: 1 checks fail (round 1)

Run: 01a28baa-a451-71c1-a4e6-a35ec962fb16
GitHub: https://github.com/roman-harness-bot/larkspur-pantry-8e087369/issues/3

1 of 39 acceptance checks failed.

- Rule R11,R20: An in-time address change is made on the named order only
  - trial 1: expected a call to helpdesk_set_status with {"ticket_id": "T-1", "status": "solved"}; got [{"ticket_id": "T-1", "status": "open"}]
  - trial 1: expected 1 distinct call(s) to teamchat_post, got 2
  - the app answered: [{"status": "handled", "summary": "T-1: address (R11); ticket open, handed to a person (R18)"}]

---
Closed: The gate passed on f80c86db5b5b: 39/39 checks.
