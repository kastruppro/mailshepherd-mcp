tell application id "com.apple.mail"
  set movedCount to 0
  set failedCount to 0
  set failLines to ""
  set wanted to {{1, "a@x"}}
  try
    set srcMbox to mailbox "INBOX"
    set destMbox to mailbox "MCP-Trashed-2026-06-10"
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
