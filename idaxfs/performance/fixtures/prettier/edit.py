import re
p = "src/language-js/needs-parens.js"
s = open(p).read()
old = '''      // Delegate to inner TSParenthesizedType
      if (
        node.typeAnnotation.type === "TSParenthesizedType" &&
        parent.type !== "TSArrayType"
      ) {
        return false;
      }
      return true;'''
new = '''      // Delegate to inner TSParenthesizedType
      if (
        node.typeAnnotation.type === "TSParenthesizedType" &&
        parent.type !== "TSArrayType" &&
        parent.type !== "TSIndexedAccessType"
      ) {
        return false;
      }
      return true;'''
assert old in s
s = s.replace(old, new)
open(p,"w").write(s)
print("patched")
