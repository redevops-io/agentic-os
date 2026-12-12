// UNCOMPILED. Read-only API page: /api/redevops/ledger/v1.0/companies({id})/bankLedgerEntries
// Serves the contract's "deposit as the books see it": match on externalDocumentNumber = payout id, or description containing 'redevops:payout=<id>;'.
page 50101 "RDO Bank Ledger Entries"
{
    PageType = API;
    APIPublisher = 'redevops';
    APIGroup = 'ledger';
    APIVersion = 'v1.0';
    EntityName = 'bankLedgerEntry';
    EntitySetName = 'bankLedgerEntries';
    SourceTable = "Bank Account Ledger Entry";
    ODataKeyFields = SystemId;
    Editable = false;
    InsertAllowed = false;
    ModifyAllowed = false;
    DeleteAllowed = false;
    DelayedInsert = true;
    Extensible = false;

    layout
    {
        area(Content)
        {
            repeater(Group)
            {
                field(id; Rec.SystemId) { Caption = 'Id'; }
                field(entryNumber; Rec."Entry No.") { Caption = 'Entry No.'; }
                field(bankAccountNumber; Rec."Bank Account No.") { Caption = 'Bank Account No.'; }
                field(postingDate; Rec."Posting Date") { Caption = 'Posting Date'; }
                field(documentNumber; Rec."Document No.") { Caption = 'Document No.'; }
                field(externalDocumentNumber; Rec."External Document No.") { Caption = 'External Document No.'; }
                field(description; Rec.Description) { Caption = 'Description'; }
                field(amount; Rec.Amount) { Caption = 'Amount'; }
                field(open; Rec.Open) { Caption = 'Open'; }
            }
        }
    }
}
