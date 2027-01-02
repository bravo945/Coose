# Maps

Maps give the narrator a sense of distance and direction. Each `.yaml` file in this folder is one map: a grid of symbols, and a legend saying what each symbol is meant to be. Maps are optional, and they are sketches, not the whole world. The narrator can still invent what a map leaves out.

```yaml
name: Old Harbour
cell: 10 m                 # what one cell of the grid measures, in any unit
inside: Saltmarsh          # optional: the place on a larger map that this one zooms into
walking_speed: 4 km/h      # optional: 4.5 km/h if left out
grid: |
  ....####G####....
  ....#.......#....
  ....#..MMM..#....
  ....#..MMM..#....
  ....#########....
  ~~~~~~~~~~~~~~~~~
legend:
  "#": {name: Harbour wall, what: "Four metres of rough stone.", barrier: true}
  G: {name: North gate, what: "The only way in. Shut at dusk."}
  M: {name: Fish market, what: "Covered stalls, busy until noon."}
  "~": The sea
```

- **Grid:** the top is north. Use `.` for empty ground. A symbol's cells can form any shape, and every cell with that symbol is the same place.
- **Cell:** pick what suits the map: `1 m` for a room, `2 km` for a region, `3 light-years` for a galaxy, even `1 days` for a journey. Walking times are worked out only for lengths (m, km, ft, yd, mi).
- **Legend:** every symbol needs a `name`; `what` describes it. Put quotes around symbols such as `"#"` and `"~"`. `barrier: true` marks something that blocks the way, such as a wall or a river, so the narrator is told when a place is on the other side of it.
- **Names:** characters are placed by name, so name places the way locations are written in play ("North gate").

The narrator never reads the grid itself. The game measures it and tells the narrator, in words, how far and which way everything is. The narrator says where characters end up, and can mark new places it invents so they stay where they were put.

`coose map <story>` checks the files, and `coose map <story> "North gate"` shows what the narrator is told from there. Story admins see every map in the Admin chatroom; `/place` moves someone and `/unmark` removes a place the narrator added. Players don't see maps.

If you resize a grid during a game, people standing at a distance from a named place go back to wherever their written location puts them.
