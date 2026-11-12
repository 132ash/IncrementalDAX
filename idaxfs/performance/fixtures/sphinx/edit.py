import re
p='sphinx/domains/cpp.py'
s=open(p).read()

# 1. ASTNumberLiteral: add suffix
old='''class ASTNumberLiteral(ASTLiteral):
    def __init__(self, data: str) -> None:
        self.data = data

    def _stringify(self, transform: StringifyTransform) -> str:
        return self.data

    def get_id(self, version: int) -> str:
        return "L%sE" % self.data
'''
new='''class ASTNumberLiteral(ASTLiteral):
    def __init__(self, data: str, suffix: str = None) -> None:
        self.data = data
        self.suffix = suffix

    def _stringify(self, transform: StringifyTransform) -> str:
        if self.suffix:
            return self.data + self.suffix
        else:
            return self.data

    def get_id(self, version: int) -> str:
        if self.suffix:
            return "L%sE%s" % (self.data, self.suffix)
        else:
            return "L%sE" % self.data
'''
assert old in s
s=s.replace(old,new)

# 2. ASTStringLiteral: add suffix
old='''class ASTStringLiteral(ASTLiteral):
    def __init__(self, data: str) -> None:
        self.data = data

    def _stringify(self, transform: StringifyTransform) -> str:
        return self.data

    def get_id(self, version: int) -> str:
        # note: the length is not really correct with escaping
        return "LA%d_KcE" % (len(self.data) - 2)
'''
new='''class ASTStringLiteral(ASTLiteral):
    def __init__(self, data: str, suffix: str = None) -> None:
        self.data = data
        self.suffix = suffix

    def _stringify(self, transform: StringifyTransform) -> str:
        if self.suffix:
            return self.data + self.suffix
        else:
            return self.data

    def get_id(self, version: int) -> str:
        # note: the length is not really correct with escaping
        if self.suffix:
            return "LA%d_KcE%s" % (len(self.data) - 2, self.suffix)
        else:
            return "LA%d_KcE" % (len(self.data) - 2)
'''
assert old in s
s=s.replace(old,new)

# 3. ASTCharLiteral: add suffix
old='''class ASTCharLiteral(ASTLiteral):
    def __init__(self, prefix: str, data: str) -> None:
        self.prefix = prefix  # may be None when no prefix
        self.data = data
        assert prefix in _id_char_from_prefix
        self.type = _id_char_from_prefix[prefix]
        decoded = data.encode().decode('unicode-escape')
        if len(decoded) == 1:
            self.value = ord(decoded)
        else:
            raise UnsupportedMultiCharacterCharLiteral(decoded)

    def _stringify(self, transform: StringifyTransform) -> str:
        if self.prefix is None:
            return "'" + self.data + "'"
        else:
            return self.prefix + "'" + self.data + "'"

    def get_id(self, version: int) -> str:
        return self.type + str(self.value)
'''
new='''class ASTCharLiteral(ASTLiteral):
    def __init__(self, prefix: str, data: str, suffix: str = None) -> None:
        self.prefix = prefix  # may be None when no prefix
        self.data = data
        self.suffix = suffix
        assert prefix in _id_char_from_prefix
        self.type = _id_char_from_prefix[prefix]
        decoded = data.encode().decode('unicode-escape')
        if len(decoded) == 1:
            self.value = ord(decoded)
        else:
            raise UnsupportedMultiCharacterCharLiteral(decoded)

    def _stringify(self, transform: StringifyTransform) -> str:
        if self.prefix is None:
            res = "'" + self.data + "'"
        else:
            res = self.prefix + "'" + self.data + "'"
        if self.suffix:
            res += self.suffix
        return res

    def get_id(self, version: int) -> str:
        if self.suffix:
            return self.type + str(self.value) + self.suffix
        else:
            return self.type + str(self.value)
'''
assert old in s
s=s.replace(old,new)

open(p,'w').write(s)
print("AST nodes updated")
