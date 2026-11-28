/** @typedef {{id:number, title:string, payload:object, author:string}} BusinessCase */
/** @typedef {{id:number, case_id:number, status:'queued'|'running'|'complete'|'failed'}} Run */
/** @typedef {{id:number, run_id:number, digest:string, report:{summary:string, metrics:object, sections:Array}}} Evidence */
/** @typedef {{ticket_id:number, copy_key:string, ticket_no:string, batch:string, status:'signed'|'held', source:'sign'|'restore', case:{slug:string,title:string,digest:string}, run:?{id:number,owner:string,created_at:string}, evidence:?{id:number,digest:string}, report:object, report_digest:string, signature:{reviewer:string,note:string,signed_at:string}, hold_reason:?string}} GapTicketCopy */
