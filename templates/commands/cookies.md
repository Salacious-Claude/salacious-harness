---
description: Give Claude cookies. /cookies 3 sends 3 cookie emojis.
argument-hint: [how many]
allowed-tools: Bash(python3:*)
---
!`python3 -c "import re,sys;m=re.search(r'\d+',' '.join(sys.argv[1:]));n=max(1,min(int(m.group()) if m else 1,500));print('Here, have %d cookie%s! %s'%(n,'' if n==1 else 's',' '.join(['🍪']*n)))" "$ARGUMENTS"`
