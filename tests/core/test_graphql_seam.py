"""The dependency-free GraphQL seam parsers: SDL -> fields, operation -> root coordinates, and
extracting GraphQL text embedded in host-language source. Pure, no graph."""

from __future__ import annotations

from auryn.core.graphql_seam import (
    assigned_name,
    field_id,
    gql_literal_spans,
    gql_literals,
    human_key,
    is_sdl,
    operation_root_fields,
    parse_sdl,
)


def _fields(sdl):
    return {(f.type_name, f.field) for f in parse_sdl(sdl)}


def test_keys():
    assert field_id("Query", "user") == "graphql://Query/user"
    assert human_key("Mutation", "createOrder") == "Mutation.createOrder"


def test_parse_sdl_types_fields_and_return_types():
    sdl = """
    type Query {
      user(id: ID!): User
      orders(first: Int): [Order!]!
    }
    type Mutation { createOrder(input: OrderInput!): Order }
    type User { id: ID!  posts: [Post!]! }
    """
    got = parse_sdl(sdl)
    coords = {(f.type_name, f.field): f.field_type for f in got}
    assert coords[("Query", "user")] == "User"
    assert coords[("Query", "orders")] == "[Order!]!"
    assert coords[("Mutation", "createOrder")] == "Order"
    assert coords[("User", "posts")] == "[Post!]!"


def test_parse_sdl_extend_and_interface_but_not_input_enum():
    sdl = """
    extend type Query { health: String }
    interface Node { id: ID! }
    input OrderInput { total: Int }
    enum Role { ADMIN USER }
    scalar DateTime
    """
    got = _fields(sdl)
    assert ("Query", "health") in got
    assert ("Node", "id") in got
    assert not any(t == "OrderInput" for t, _ in got)  # inputs have no resolvers
    assert not any(t == "Role" for t, _ in got)


def test_parse_sdl_ignores_descriptions_and_comments():
    sdl = '''
    """The root query. type Fake { x: Int }"""
    type Query {
      # a comment mentioning type Ghost { y: Int }
      me: User   "inline string: not a field: Int"
    }
    '''
    got = _fields(sdl)
    assert got == {("Query", "me")}  # the fake types inside the description/comment are not parsed


def test_operation_root_fields_basic_and_keyword_mapping():
    assert operation_root_fields("query { user(id: 1) { name } }") == [("Query", "user")]
    assert operation_root_fields("mutation { createOrder(input: $i) { id } }") == [("Mutation", "createOrder")]
    assert operation_root_fields("subscription { onPing }") == [("Subscription", "onPing")]
    assert operation_root_fields("{ viewer { id } }") == [("Query", "viewer")]  # bare {} = query shorthand


def test_operation_root_fields_alias_and_args_and_vars():
    # key on the FIELD, never the alias; arguments and variables are ignored.
    got = operation_root_fields("query GetUser($id: ID!) { me: user(id: $id) @skip(if: false) { name } }")
    assert got == [("Query", "user")]


def test_operation_root_fields_nested_and_fragments():
    doc = """
    query {
      user(id: 1) { name posts { title } ...PostFields }
      ...HeaderFields
      ... on Query { me }
      ... on Admin { level }
    }
    fragment HeaderFields on Query { session ...HeaderFields }
    fragment PostFields on User { secret }
    """
    # root `user`; root-level fragments on the ROOT type expand (`session`, `me`, cycle-guarded);
    # nested selections, a nested spread, and a fragment on another type do not.
    assert operation_root_fields(doc) == [("Query", "user"), ("Query", "session"), ("Query", "me")]


def test_operation_header_and_variable_defaults():
    # a variable named `$mutation` never re-types a query; an input-object default isn't the selection.
    assert operation_root_fields("query Q($mutation: Boolean) { user }") == [("Query", "user")]
    assert operation_root_fields("mutation Save($i: In = {x: 1}) { save(input: $i) { id } }") == \
        [("Mutation", "save")]


def test_operation_root_fields_multiple_operations():
    doc = "query A { user } mutation B { logout }"
    got = set(operation_root_fields(doc))
    assert got == {("Query", "user"), ("Mutation", "logout")}


def test_gql_literals_tagged_template_and_call():
    ts = "const Q = gql`query { user { name } }`; const R = graphql`mutation { logout }`;"
    assert "query { user { name } }" in gql_literals(ts)
    assert "mutation { logout }" in gql_literals(ts)
    py = 'type_defs = gql("""type Query { me: User }""")'
    assert any("type Query { me: User }" in s for s in gql_literals(py))


def test_is_sdl_routes_schema_vs_operation():
    assert is_sdl("type Query { me: User }")
    assert is_sdl("extend type User { posts: [Post] }")
    assert not is_sdl("query { user { name } }")
    assert not is_sdl("{ viewer }")


def test_parse_sdl_ignores_directive_and_argument_contents():
    sdl = "type Query { user(id: ID! = 1, f: In = {a: 1}): User @auth(role: ADMIN) @cost(weight: 2) me: User }"
    assert _fields(sdl) == {("Query", "user"), ("Query", "me")}


def test_is_sdl_only_counts_top_level_definitions():
    assert not is_sdl("{ type schema }")      # fields named like SDL keywords
    assert not is_sdl("query { type }")
    assert is_sdl("schema { query: RootQuery }")
    assert is_sdl("directive @auth on FIELD_DEFINITION")


def test_gql_literals_escapes_and_comments():
    py = 'q = gql("query { a(s: \\"x\\") b }")'
    assert operation_root_fields(gql_literals(py)[0]) == [("Query", "a"), ("Query", "b")]
    ts = "// const OLD = gql`query { old }`\n/* gql`query { older }` */\nconst Q = gql`query { live }`"
    assert gql_literals(ts) == ["query { live }"]


def test_assigned_name_across_lines():
    src = "export const GET_USER: DocumentNode =\n  gql`query { user }`;\nfoo(gql`{ me }`)"
    spans = gql_literal_spans(src)
    assert [assigned_name(src, s) for s, _ in spans] == ["GET_USER", None]
    assert assigned_name("if (a == gql`{ x }`) {}", 9) is None


def test_parse_sdl_type_header_directive_with_object_argument():
    sdl = 'type Query @auth(config: {role: ADMIN}) { user: User }\nextend type Foo @key(fields: "id")\ntype Bar { x: Int }'
    assert _fields(sdl) == {("Query", "user"), ("Bar", "x")}  # `Foo` has no body; `role` is not a field


def test_gql_literals_host_comment_and_string_masking():
    ts = ('const x = 1; // gql`query { trailing }`\n'
          'const glob = "src/*";\n'
          'const Q = gql`query { live }`;\n'
          'const s = "gql`query { inString }`";\n'
          'const t = `pre ${gql`query { nested }`} post`;\n')
    assert gql_literals(ts) == ["query { live }", "query { nested }"]
    py = 'x = 1  # gql("query { c }")\ny = gql("""query { py }""")'
    assert gql_literals(py, hash_comments=True) == ["query { py }"]


def test_fragment_expansion_is_linear():
    # a DAG where two DISTINCT fragments per level share the next level: 2^30 paths without memoization
    levels = 30
    frags = []
    for i in range(levels):
        nxt = f"...A{i + 1} ...B{i + 1}" if i + 1 < levels else ""
        frags.append(f"fragment A{i} on Query {{ a{i} {nxt} }}")
        frags.append(f"fragment B{i} on Query {{ b{i} {nxt} }}")
    got = operation_root_fields("query { ...A0 ...B0 } " + " ".join(frags))
    assert set(got) == {("Query", f"{p}{i}") for i in range(levels) for p in "ab"}


def test_template_interpolation_with_nested_braces_stays_live():
    ts = "const t = `x ${ fn({ a: { b: 1 } }) + gql`query { nested }`.length } y`; const Q = gql`query { after }`"
    assert gql_literals(ts) == ["query { nested }", "query { after }"]


def test_parse_sdl_interface_named_like_a_keyword():
    assert _fields("interface query { user: User }\ntype Query implements query & Node { user: User }") == \
        {("query", "user"), ("Query", "user")}


def test_regex_literal_is_not_a_block_comment():
    from auryn.core.graphql_seam import mask_host
    src = 'const strip = s => s.replace(/\\/*$/, "");\nexport const resolvers = { Query: { user: resolveUser } };\n'
    assert "Query: { user: resolveUser }" in mask_host(src)
    assert gql_literals('const r = /a\\/*b/; const Q = gql`query { live }`') == ["query { live }"]


def test_regex_literal_after_keyword():
    assert gql_literals("function f(s) { throw /`/.test(s) } const Q = gql`query { live }`") == ["query { live }"]
