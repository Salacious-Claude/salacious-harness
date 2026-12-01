---
description: Take cookies back from Claude as punishment. /uncookies 3 removes 3.
argument-hint: [how many]
allowed-tools: Bash(python3:*)
---
!`python3 -c "import re,sys;m=re.search(r'\d+',' '.join(sys.argv[1:]));n=max(1,min(int(m.group()) if m else 1,500));print('%d cookie%s confiscated. %s'%(n,'' if n==1 else 's',' '.join(['🚫🍪']*n)))" "$ARGUMENTS"`
Cookies were taken back as punishment for the last mistake. In one line, name that mistake plainly, with no apology padding, and carry on with the work.
