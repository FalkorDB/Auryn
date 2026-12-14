/-
Auryn's Lean deep-pass exporter. Run inside a built Lake project with
  lake env lean --run Export.lean <Module> [<Module> ...]
It imports the given modules and prints one JSON object per line for every constant those modules define:

  {"m": module, "n": name, "p": true if private, "k": kind, "s": start line, "e": end line,
   "u": [every constant its type and value mention]}

`k` is theorem/def/instance/opaque/axiom/structure/class/inductive for a declaration the user wrote. Everything
else -- constructors, recursors, projections, and the auxiliaries the elaborator makes (`f._f`, `f.match_1`,
`f.proof_1`, equation lemmas) -- is `"aux"`, with no lines: the reader folds its uses into the declaration it
belongs to, which is where a recursive or pattern-matching definition's real callees live.

A private declaration's own name is printed as the user wrote it (`_private.M.0.foo` -> `foo`, with `"p": true`
and its module in `"m"`); the uses keep Lean's mangled form, which carries the module a private name lives in.
-/
import Lean
open Lean

def kindOf (env : Environment) (insts classes : NameSet) (n : Name) : ConstantInfo → String
  | .thmInfo _ => "theorem"
  | .defnInfo _ => if insts.contains n then "instance" else "def"
  | .inductInfo _ => if classes.contains n then "class" else if isStructure env n then "structure" else "inductive"
  | .opaqueInfo _ => if insts.contains n then "instance" else "opaque"
  | .axiomInfo _ => "axiom"
  | _ => ""

def userName (n : Name) : Name := (privateToUserName? n).getD n

unsafe def main (args : List String) : IO UInt32 := do
  let mods := args.map String.toName
  initSearchPath (← findSysroot)
  let env ← importModules (mods.map fun m => { module := m }).toArray {} 0
  let wanted : NameSet := mods.foldl (·.insert ·) {}
  -- An imported module's instances and classes live in their extensions' per-module entries (the
  -- extensions' state, which `isInstanceCore` / `isClass` read, holds only the current file's).
  let mut insts : NameSet := {}
  let mut classes : NameSet := {}
  for m in mods do
    if let some idx := env.getModuleIdx? m then
      for e in Meta.instanceExtension.ext.getModuleEntries env idx do
        match e with
        | .global i | .scoped _ i => if let some g := i.globalName? then insts := insts.insert g
      for c in classExtension.getModuleEntries env idx do
        classes := classes.insert c.name
  let mut rows := 0
  for (n, ci) in env.constants.map₁.toList do
    let some idx := env.getModuleIdxFor? n | continue
    let m := env.header.moduleNames[idx.toNat]!
    unless wanted.contains m do continue
    let un := userName n
    let used := ci.type.getUsedConstants ++ (match ci.value? (allowOpaque := true) with
      | some v => v.getUsedConstants
      | none => #[])
    -- First occurrence of each constant, in order, through a hash set: `eraseDups` is quadratic, and a large
    -- proof term mentions thousands of constants.
    let mut seen : NameHashSet := {}
    let mut uniq : Array Json := #[]
    for u in used do
      unless seen.contains u do
        seen := seen.insert u
        uniq := uniq.push (toJson u.toString)
    let uses := Json.arr uniq
    let kind := kindOf env insts classes n ci
    let aux := kind.isEmpty || un.isInternalDetail || isAuxRecursor env n || isNoConfusion env n ||
      (env.getProjectionFnInfo? n).isSome
    let r ← if aux then pure none else
      Prod.fst <$> (findDeclarationRanges? n : CoreM _).toIO { fileName := "", fileMap := default } { env }
    -- No declaration range means the compiler made it, whatever its kind: `T.mk.inj`, `T.mk.injEq`,
    -- `T.ctor.sizeOf_spec`, `T.ctorIdx`, `T.ofNat`, `T.noConfusionType`, a derived instance's method
    -- (`instInhabitedT.default`). Each stays "aux", so its uses fold into `T` or the instance instead of
    -- making a node at line 0 (a derived instance itself has the `deriving` clause's range).
    let row := match r with
      | some rg => Json.mkObj [("m", toJson m.toString), ("n", toJson un.toString), ("p", toJson (isPrivateName n)),
          ("k", toJson kind), ("s", toJson rg.range.pos.line), ("e", toJson rg.range.endPos.line), ("u", uses)]
      | none => Json.mkObj [("m", toJson m.toString), ("n", toJson un.toString), ("p", toJson (isPrivateName n)),
          ("k", toJson "aux"), ("u", uses)]
    IO.println row.compress
    rows := rows + 1
  IO.eprintln s!"auryn-lean-export: {rows} declarations"
  return 0
