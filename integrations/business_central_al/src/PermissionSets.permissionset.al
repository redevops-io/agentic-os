// UNCOMPILED. Two least-privilege sets; never assign SUPER to the Entra applications. Combine with the system sets named in the doc.
permissionset 50100 "RDO LEDGER READ"
{
    Assignable = true;
    Caption = 'ReDevOps ledger read-only';
    Permissions =
        tabledata "Cust. Ledger Entry" = R,
        tabledata "Bank Account Ledger Entry" = R,
        page "RDO Cust. Ledger Entries" = X,
        page "RDO Bank Ledger Entries" = X;
}

permissionset 50101 "RDO JOURNAL POST"
{
    Assignable = true;
    Caption = 'ReDevOps journal write and post';
    Permissions =
        tabledata "Gen. Journal Batch" = R,
        tabledata "Gen. Journal Line" = RIMD,
        page "RDO Journal Batches" = X,
        codeunit "Gen. Jnl.-Post Batch" = X;
}
