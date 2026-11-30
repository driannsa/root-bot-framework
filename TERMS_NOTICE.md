# Terms notice: canonical wording

This file is the ONE canonical source for the wording this project
uses about Root's Terms of Use. The risk section of `README.md`
carries an exact copy of the block between the TERMS-NOTICE
markers below, and the test suite
(`tests/test_terms_notice.py`) fails if the two drift apart. Other
surfaces copy from here, never from each other.

The wording was verified claim by claim against the live Terms of
Use at https://www.rootapp.com/terms-of-use as read on 2026-11-30.
The live page's header states "Effective: February 19, 2026"
and no last-updated date; the header line is not part of the
page's body text, so a plain text fetch misses it (confirmed in
a rendered browser view on 2026-11-30).
To update the wording: re-read the live page, re-verify every
claim, then change this file and the README block together.

<!-- TERMS-NOTICE:BEGIN -->
This framework signs in as an ordinary user account. Root's Terms
of Use do not permit reverse engineering of the Service (Section
2.2), attempts to decipher transmissions to or from the servers
running the Service, or the use of a robot, spider, or other
automated device to monitor or copy the Service (Section 2.5).
Root may suspend access to the Service temporarily and without
notice where it reasonably suspects a breach of these Terms
(Section 1.3), and may terminate your permission to use the
Service immediately and without prior notice if you commit a
breach of these Terms (Section 13). Using this framework may get
the account banned, and you use it at your own risk. Use a
throwaway account. The token is a full login.

The clauses this rests on, in Root's words:

- "You may not: (i) cause, permit or authorize the modification,
  copying, creation of derivative works, translation, reverse
  engineering, decomplication, disassembly, or hacking of the
  Service" (Section 2.2)
- "attempt to decipher any transmissions to or from the servers
  running the Service" (Section 2.5)
- "via use of a robot, spider, or other automated device to
  monitor or copy the Service or any information provided by the
  Service" (Section 2.5)
- "Access to the Service may be suspended temporarily and
  without notice" (Section 1.3)
- "We may terminate these Terms and/or terminate your permission
  to use the Service immediately, without prior notice or
  liability, if (a) you commit any breach of these Terms"
  (Section 13)

Read the live Terms of Use at
https://www.rootapp.com/terms-of-use (effective February 19,
2026, as read on 2026-11-30; terms may change, check the live
page). This summary is not legal advice.
<!-- TERMS-NOTICE:END -->

## Related canonical line

The README risk section ends with this line on its own, and it is
part of the canonical wording even though it is not repeated
inside the block above:

> Unofficial project, not affiliated with Root Communications, Inc.

("Root Communications, Inc." is the company name given in the
introduction of the live Terms of Use.)
