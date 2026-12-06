"""The dependency-free GraphQL seam parsers: SDL -> fields, operation -> root coordinates, and
extracting GraphQL text embedded in host-language source. Pure, no graph."""

from __future__ import annotations

from auryn.core.graphql_seam import (
    field_id,
    gql_literals,
    human_key,
    is_sdl,
    norm_key,
    operation_root_fields,
    parse_sdl,
)


def _fields(sdl):
    return {(f.type_name, f.field) for f in parse_sdl(sdl)}


def test_keys():
    assert field_id("Query", "user") == "graphql://Query/user"
    assert human_key("Mutation", "createOrder") == "Mutation.createOrder"
    assert norm_key("Query", "User") == ("query", "user")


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


def test_operation_root_fields_skips_fragments_and_nested():
    doc = """
    query {
      user(id: 1) { name posts { title } }
      ...HeaderFields
      ... on Admin { level }
    }
    fragment HeaderFields on Query { session }
    """
    got = operation_root_fields(doc)
    # root `user` only; `posts`/`title`/`name` are nested; fragment spreads skipped; the top-level
    # `fragment` definition is not an operation.
    assert ("Query", "user") in got
    assert not any(f in ("posts", "title", "name", "session", "level") for _, f in got)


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
