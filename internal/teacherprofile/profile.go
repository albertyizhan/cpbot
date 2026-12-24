package teacherprofile

import (
	"fmt"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Profile contains the public information entered separately from account binding.
type Profile struct {
	Region        string
	Contact       string
	Bidirectional string
	Price         string
}

func (p Profile) Text(name string) string {
	return fmt.Sprintf("👱‍♀️艺名：%s\n\n📫地区：%s\n\n💌联系：%s\n\n🪅双向；%s\n\n💲价格：%s",
		name, p.Region, p.Contact, p.Bidirectional, p.Price)
}

// Parse accepts the labelled template, including multi-line values and optional emoji.
func Parse(text, name string) (Profile, error) {
	var profile Profile
	if utf8.RuneCountInString(text) > 1500 || strings.ContainsRune(text, '\x00') {
		return profile, fmt.Errorf("老师资料合计最多 1500 字，且不能包含空字符。")
	}
	fields := map[string]string{}
	current := ""
	for _, raw := range strings.Split(strings.ReplaceAll(text, "\r\n", "\n"), "\n") {
		line := strings.TrimSpace(raw)
		if line == "" {
			continue
		}
		header := strings.TrimLeftFunc(line, func(r rune) bool { return !unicode.Is(unicode.Han, r) })
		separator := strings.IndexAny(header, "：:；;")
		label, value := header, ""
		if separator >= 0 {
			_, width := utf8.DecodeRuneInString(header[separator:])
			label, value = strings.TrimSpace(header[:separator]), header[separator+width:]
		}
		switch label {
		case "艺名", "地区", "联系", "双向", "价格":
			if separator >= 0 {
				if _, exists := fields[label]; exists {
					return profile, fmt.Errorf("“%s”重复，请一次只填写一位老师。", label)
				}
				current = label
				fields[current] = strings.TrimSpace(value)
				continue
			}
		}
		if current == "" {
			return profile, fmt.Errorf("请按模板填写艺名、地区、联系、双向和价格。")
		}
		fields[current] = strings.TrimSpace(fields[current] + "\n" + line)
	}
	if value, exists := fields["艺名"]; exists && value != name {
		return profile, fmt.Errorf("艺名须与上一步的“%s”一致，请一次只填写一位老师。", name)
	}
	for _, label := range []string{"地区", "联系", "双向", "价格"} {
		if fields[label] == "" {
			return profile, fmt.Errorf("请填写“%s”，未知可填“未提供”。", label)
		}
	}
	profile = Profile{Region: fields["地区"], Contact: fields["联系"], Bidirectional: fields["双向"], Price: fields["价格"]}
	return profile, nil
}
