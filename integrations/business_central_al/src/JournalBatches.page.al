// UNCOMPILED. FALLBACK ONLY: used when `journals({id})/Microsoft.NAV.post` does not post a customer-payment (cash receipts) batch
// (qualification step W2 settles this). It exposes ONLY batches whose name starts with 'RDO' and posts only those, so the action can
// never post anyone else's journal. Route: POST /api/redevops/ledger/v1.0/companies({id})/rdoJournalBatches({batchId})/Microsoft.NAV.post
page 50102 "RDO Journal Batches"
{
    PageType = API;
    APIPublisher = 'redevops';
    APIGroup = 'ledger';
    APIVersion = 'v1.0';
    EntityName = 'rdoJournalBatch';
    EntitySetName = 'rdoJournalBatches';
    SourceTable = "Gen. Journal Batch";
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
                field(templateName; Rec."Journal Template Name") { Caption = 'Template'; }
                field(name; Rec.Name) { Caption = 'Name'; }
            }
        }
    }

    trigger OnOpenPage()
    begin
        Rec.FilterGroup(2);
        Rec.SetFilter(Name, 'RDO*');
        Rec.FilterGroup(0);
    end;

    [ServiceEnabled]
    procedure Post(var ActionContext: WebServiceActionContext)
    var
        GenJournalLine: Record "Gen. Journal Line";
    begin
        if not Rec.Name.StartsWith('RDO') then
            Error('Only journal batches named RDO* can be posted through this API.');
        GenJournalLine.SetRange("Journal Template Name", Rec."Journal Template Name");
        GenJournalLine.SetRange("Journal Batch Name", Rec.Name);
        if not GenJournalLine.FindFirst() then
            Error('There is nothing to post.');
        Codeunit.Run(Codeunit::"Gen. Jnl.-Post Batch", GenJournalLine);
        ActionContext.SetObjectType(ObjectType::Page);
        ActionContext.SetObjectId(Page::"RDO Journal Batches");
        ActionContext.AddEntityKey(Rec.FieldNo(SystemId), Rec.SystemId);
        ActionContext.SetResultCode(WebServiceActionResultCode::Updated);
    end;
}
