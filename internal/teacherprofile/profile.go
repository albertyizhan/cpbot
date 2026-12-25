package teacherprofile

import "fmt"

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
