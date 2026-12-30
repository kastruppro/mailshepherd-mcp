tell application id "com.apple.mail"
  set movedCount to 0
  set failedCount to 0
  set failLines to ""
  set wanted to {{3, "c@x"}}
  try
    set srcMbox to mailbox "Work/Projects"
    set destAcct to missing value
    repeat with acct in accounts
      set acctId to (id of acct as string)
      if acctId is "ACCT-9" then
        set destAcct to acct
        exit repeat
      end if
    end repeat
    if destAcct is missing value then error "account not found: " & "ACCT-9"
    set destMbox to mailbox "MCP-Trashed-2026-06-10" of destAcct
    repeat with i from 1 to count of wanted
      set {msgNo, msgId} to item i of wanted
      try
        set msg to «class mssg» id msgNo of srcMbox
        if (message id of msg) is not msgId then error "the number now belongs to another message"
        move msg to destMbox
        set movedCount to movedCount + 1
      on error errMsg
        set failedCount to failedCount + 1
        set failLines to failLines & "FAIL:" & msgNo & tab & errMsg & linefeed
      end try
    end repeat
  on error errMsg
    repeat with i from 1 to count of wanted
      set failedCount to failedCount + 1
      set failLines to failLines & "FAIL:" & (item 1 of item i of wanted) & tab & errMsg & linefeed
    end repeat
  end try
  set wanted to {{1, "a@x"}, {2, "b@x"}}
  try
    set srcAcct to missing value
    repeat with acct in accounts
      set acctId to (id of acct as string)
      if acctId is "ACCT-1" then
        set srcAcct to acct
        exit repeat
      end if
    end repeat
    if srcAcct is missing value then error "account not found: " & "ACCT-1"
    set srcMbox to mailbox "INBOX" of srcAcct
    set destAcct to missing value
    repeat with acct in accounts
      set acctId to (id of acct as string)
      if acctId is "ACCT-9" then
        set destAcct to acct
        exit repeat
      end if
    end repeat
    if destAcct is missing value then error "account not found: " & "ACCT-9"
    set destMbox to mailbox "MCP-Trashed-2026-06-10" of destAcct
    repeat with i from 1 to count of wanted
      set {msgNo, msgId} to item i of wanted
      try
        set msg to «class mssg» id msgNo of srcMbox
        if (message id of msg) is not msgId then error "the number now belongs to another message"
        move msg to destMbox
        set movedCount to movedCount + 1
      on error errMsg
        set failedCount to failedCount + 1
        set failLines to failLines & "FAIL:" & msgNo & tab & errMsg & linefeed
      end try
    end repeat
  on error errMsg
    repeat with i from 1 to count of wanted
      set failedCount to failedCount + 1
      set failLines to failLines & "FAIL:" & (item 1 of item i of wanted) & tab & errMsg & linefeed
    end repeat
  end try
  set wanted to {{4, "d@x"}}
  try
    set srcAcct to missing value
    repeat with acct in accounts
      set acctId to (id of acct as string)
      if acctId is "ACCT-2" then
        set srcAcct to acct
        exit repeat
      end if
    end repeat
    if srcAcct is missing value then error "account not found: " & "ACCT-2"
    set srcMbox to mailbox "Archive" of srcAcct
    set destAcct to missing value
    repeat with acct in accounts
      set acctId to (id of acct as string)
      if acctId is "ACCT-9" then
        set destAcct to acct
        exit repeat
      end if
    end repeat
    if destAcct is missing value then error "account not found: " & "ACCT-9"
    set destMbox to mailbox "MCP-Trashed-2026-06-10" of destAcct
    repeat with i from 1 to count of wanted
      set {msgNo, msgId} to item i of wanted
      try
        set msg to «class mssg» id msgNo of srcMbox
        if (message id of msg) is not msgId then error "the number now belongs to another message"
        move msg to destMbox
        set movedCount to movedCount + 1
      on error errMsg
        set failedCount to failedCount + 1
        set failLines to failLines & "FAIL:" & msgNo & tab & errMsg & linefeed
      end try
    end repeat
  on error errMsg
    repeat with i from 1 to count of wanted
      set failedCount to failedCount + 1
      set failLines to failLines & "FAIL:" & (item 1 of item i of wanted) & tab & errMsg & linefeed
    end repeat
  end try
  return (movedCount as text) & "|" & (failedCount as text) & linefeed & failLines
end tell
