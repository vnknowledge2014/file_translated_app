// InfiTrans GraphProtocol (GAP v2.2.0, Milestone M22+M23) Cedar Authorization Policy
// Posture: default-deny; explicit `forbid` rules always override `permit` (`INV-04`, `SEC-020`).

@id("permit-agent-readonly-same-tenant")
permit (
    principal in Group::"agents-readonly",
    action in [Action::"Discover", Action::"Execute", Action::"Traverse"],
    resource
) when {
    resource has tenant
        && principal.tenant == resource.tenant
        && resource has sideEffect
        && resource.sideEffect == "NONE"
        && resource has trust
        && resource.trust != "T2"
        && resource has status
        && resource.status == "ACTIVE"
        && context.riskScore < 80
};

@id("permit-scoped-readonly")
permit (
    principal,
    action in [Action::"Discover", Action::"Execute", Action::"Traverse"],
    resource
) when {
    (principal.scopes.contains("read:all") || principal.scopes.contains("read"))
        && resource has tenant
        && principal.tenant == resource.tenant
        && resource has sideEffect
        && resource.sideEffect == "NONE"
        && resource has trust
        && resource.trust != "T2"
        && resource has status
        && resource.status == "ACTIVE"
        && context.riskScore < 80
};

// System-1 non-generative decision batch (`Query.gap.decide`) & read-only A2A resolution (`tasks:decide`).
@id("permit-decide-evaluation")
permit (
    principal,
    action == Action::"Execute",
    resource
) when {
    principal.scopes.contains("tasks:decide")
        && resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has sideEffect) || resource.sideEffect == "NONE")
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
        && context.riskScore < 80
};

@id("permit-translator-safe-mutations")
permit (
    principal in Group::"translators",
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"CancelTask"],
    resource
) when {
    resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
        && resource has sideEffect
        && (resource.sideEffect == "NONE" || resource.sideEffect == "REVERSIBLE")
        && context.riskScore < 80
};

@id("permit-scoped-translator-safe-mutations")
permit (
    principal,
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"CancelTask"],
    resource
) when {
    principal.scopes.contains("translate")
        && resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
        && resource has sideEffect
        && (resource.sideEffect == "NONE" || resource.sideEffect == "REVERSIBLE")
        && context.riskScore < 80
};

// Operator & A2A task lifecycle actions (excludes schema/policy administration).
@id("permit-operator-approved-mutations")
permit (
    principal in Group::"operators",
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"CancelTask", Action::"DecideApproval"],
    resource
) when {
    resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
};

@id("permit-scoped-operator-mutations")
permit (
    principal,
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"CancelTask", Action::"DecideApproval"],
    resource
) when {
    principal.scopes.contains("mutate:run")
        && resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
};

@id("permit-schema-admins")
permit (
    principal,
    action == Action::"AdminSchema",
    resource
) when {
    (principal in Group::"admins" || principal.scopes.contains("admin:schema"))
        && ((resource has tenant && principal.tenant == resource.tenant) || principal.scopes.contains("admin:impersonate"))
};

@id("permit-tenant-admins")
permit (
    principal in Group::"admins",
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"DecideApproval", Action::"CancelTask", Action::"ProposeSource", Action::"DecideProposal", Action::"AdminSchema", Action::"AdminIngest", Action::"AdminImpersonate", Action::"AdminPolicy"],
    resource
) when {
    (resource has tenant && principal.tenant == resource.tenant)
        || principal.scopes.contains("admin:impersonate")
};

// Admin role separation: block schema/ingest/policy/impersonate actions for non-admin callers (`GQL-064`).
@id("forbid-non-admin-schema-and-policy-ops")
forbid (
    principal,
    action in [Action::"AdminSchema", Action::"AdminIngest", Action::"AdminImpersonate", Action::"AdminPolicy"],
    resource
) when {
    !(principal in Group::"admins")
        && !(principal.scopes.contains("admin:schema"))
        && !(principal.scopes.contains("admin:impersonate"))
};

// Block offline PQC LAN peers from admin schema/ingest/impersonate/policy operations (`OPS-056`, `FED-025`).
@id("forbid-offline-lan-admin-ops")
forbid (
    principal,
    action in [Action::"AdminSchema", Action::"AdminIngest", Action::"AdminImpersonate", Action::"AdminPolicy"],
    resource
) when {
    principal has transport_origin
        && principal.transport_origin == "offline_lan_pqc"
};

// Untrusted/lower-trust transport origins (`offline_lan_pqc`, `ssh_tunnel`) require four-eyes approval on Mutate.
@id("forbid-untrusted-transport-unapproved-mutate")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    principal has transport_origin
        && (principal.transport_origin == "offline_lan_pqc" || principal.transport_origin == "ssh_tunnel")
        && !(context.approved && context.approverIsDifferent)
};

@id("forbid-cross-tenant")
forbid (
    principal,
    action,
    resource
) when {
    resource has tenant
        && principal.tenant != resource.tenant
        && !(principal.scopes.contains("admin:impersonate"))
};

@id("forbid-mutate-untrusted-t2")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    resource has trust
        && resource.trust == "T2"
};

@id("forbid-unapproved-irreversible-mutation")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    resource has sideEffect
        && (resource.sideEffect == "IRREVERSIBLE" || resource.sideEffect == "UNKNOWN")
        && !(context.approved && context.approverIsDifferent)
        && !context.isCompensation
};

@id("forbid-mutate-rule-of-two-high-risk")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    context.riskScore >= 100
        && !(context.approved && context.approverIsDifferent)
};

@id("forbid-mutate-tainted-dataflow")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    context.taintedDataflow
        && !(context.approved && context.approverIsDifferent)
};

@id("forbid-quarantined-or-disabled-resource")
forbid (
    principal,
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask"],
    resource
) when {
    resource has status
        && (resource.status == "QUARANTINED" || resource.status == "DISABLED")
};

// M19 Computer-Use (`CUA-001`..`CUA-016`): permit scoped `cua:read` non-mutating T2 Execute/Discover.
// Note: GAP snapshot composition coerces T2 operation `sideEffect` to `UNKNOWN` (`GQL-032`, `ADR-015`).
@id("permit-cua-scoped-readonly")
permit (
    principal,
    action in [Action::"Discover", Action::"Execute"],
    resource
) when {
    principal.scopes.contains("cua:read")
        && resource has tenant
        && principal.tenant == resource.tenant
        && resource has trust
        && resource.trust == "T2"
        && resource has sideEffect
        && (resource.sideEffect == "NONE" || resource.sideEffect == "UNKNOWN")
        && resource has status
        && resource.status == "ACTIVE"
        && context.riskScore < 80
};

// M19 Rule-of-Two guard: tainted CUA Execute on T2 requires four-eyes approval (`INV-04`, `CUA-006`).
@id("forbid-cua-unapproved-rule-of-two-execute")
forbid (
    principal,
    action == Action::"Execute",
    resource
) when {
    resource has trust
        && resource.trust == "T2"
        && context.taintedDataflow
        && !(context.approved && context.approverIsDifferent)
};

// M22 Opt-in T0/T1 Fleet Introspection (`PROF-006`, `INV-04`): admins only, never T2.
@id("permit-admin-fleet-introspection")
permit (
    principal,
    action == Action::"AdminSchema",
    resource
) when {
    (principal in Group::"admins" || principal.scopes.contains("admin:schema"))
        && resource has branch
        && resource.branch == "fleet_runtime"
        && (!(resource has trust) || resource.trust != "T2")
        && resource has tenant
        && principal.tenant == resource.tenant
};
