// UNCOMPILED. Read-only API page: /api/redevops/ledger/v1.0/companies({id})/custLedgerEntries
// Standard API v2.0 has no customer-ledger-entry resource, so open items and payment/credit-memo links cannot be read without it.
page 50100 "RDO Cust. Ledger Entries"
{
    PageType = API;
    APIPublisher = 'redevops';
    APIGroup = 'ledger';
    APIVersion = 'v1.0';
    EntityName = 'custLedgerEntry';
    EntitySetName = 'custLedgerEntries';
    SourceTable = "Cust. Ledger Entry";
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
                field(customerNumber; Rec."Customer No.") { Caption = 'Customer No.'; }
                field(documentType; Rec."Document Type") { Caption = 'Document Type'; }
                field(documentNumber; Rec."Document No.") { Caption = 'Document No.'; }
                field(externalDocumentNumber; Rec."External Document No.") { Caption = 'External Document No.'; }
                field(description; Rec.Description) { Caption = 'Description'; }
                field(postingDate; Rec."Posting Date") { Caption = 'Posting Date'; }
                field(amount; Rec.Amount) { Caption = 'Amount'; }
                field(remainingAmount; Rec."Remaining Amount") { Caption = 'Remaining Amount'; }
                field(open; Rec.Open) { Caption = 'Open'; }
                field(closedByEntryNo; Rec."Closed by Entry No.") { Caption = 'Closed by Entry No.'; }
                field(appliesToDocNo; Rec."Applies-to Doc. No.") { Caption = 'Applies-to Doc. No.'; }
            }
        }
    }

    trigger OnAfterGetRecord()
    begin
        Rec.CalcFields(Amount, "Remaining Amount");
    end;
}
