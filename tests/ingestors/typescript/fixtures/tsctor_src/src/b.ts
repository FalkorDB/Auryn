import { Foo, Bar } from './a';
export function make() {
  const f = new Foo(1);
  const b = new Bar();
  return f.m();
}
